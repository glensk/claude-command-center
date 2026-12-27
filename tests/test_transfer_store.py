"""The ``transfers`` table, its compare-and-set state machine and the handoff lineage (tp#1300)."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from command_center.await_store import SourceSpec
from command_center.core import Row
from command_center.models import (
    HANDOFF_MARKER_WIDTH,
    LiveSession,
    Session,
    Status,
    derive_status,
    handoff_marker,
)
from command_center.store import Store
from command_center.transfer_store import (
    ACCEPTED,
    AUTHORIZED,
    DEFERRED,
    FAILED,
    FINALIZED,
    OPENED,
    PREPARED,
    TRANSFER_STATES,
    TRANSITIONS,
    UNCLAIMED_NOTE,
    Transfer,
    TransferConflict,
    new_transfer_id,
)
from command_center.views import ls as ls_view

NOW = 1_800_000_000_000


def _transfer(source: str = "src-1", **kw: object) -> Transfer:
    base: dict[str, object] = {
        "transfer_id": new_transfer_id(),
        "source_session": source,
        "target_session": "tgt-1",
        "target_label": "private",
        "cwd": "/repo",
        "source_aim": "tp#1 done",
        "prompt_sha256": "ab" * 32,
    }
    base.update(kw)
    return Transfer(**base)  # type: ignore[arg-type]


def _force_state(store: Store, transfer_id: str, state: str) -> None:
    store.conn.execute("UPDATE transfers SET state = ? WHERE transfer_id = ?", (state, transfer_id))
    store.conn.commit()


def test_migration_adds_columns_and_table_to_an_old_db(tmp_path: Path) -> None:
    """A DB from before the feature gains the lineage columns and the table on open."""
    path = tmp_path / "old.db"
    with Store(path) as store:
        store.ensure("s1", cwd="/repo")
    conn = sqlite3.connect(path)
    for column in ("handed_off_to", "handed_off_from", "handed_off_at"):
        conn.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
    conn.execute("DROP TABLE transfers")
    conn.commit()
    conn.close()
    with Store(path) as store:
        session = store.get("s1")
        assert session is not None and session.handed_off_to is None
        store.set_handoff_lineage("s1", "s2", NOW)
        got = store.get("s1")
        assert got is not None
        assert (got.handed_off_to, got.handed_off_at, got.status) == ("s2", NOW, "handed_off")
        created = store.create_transfer(_transfer("s1"), NOW)
        assert created.state == PREPARED and created.created_at == NOW


def test_round_trip_keeps_every_snapshot_field(tmp_path: Path) -> None:
    with Store(tmp_path / "db") as store:
        want = _transfer(no_codex=True, capped=True, llm_overseer="opus-5", source_aim_rev=3)
        got = store.create_transfer(want, NOW)
        assert got.snapshot() == want.snapshot()
        assert got.no_codex is True and got.capped is True
        assert store.active_transfer("src-1") == got
        assert store.transfers_of("tgt-1") == [got]


@pytest.mark.parametrize("start", TRANSFER_STATES)
@pytest.mark.parametrize("target", TRANSFER_STATES)
def test_every_transition_legal_or_refused(tmp_path: Path, start: str, target: str) -> None:
    """Exactly the edges in TRANSITIONS succeed; everything else changes nothing."""
    with Store(tmp_path / "db") as store:
        tid = store.create_transfer(_transfer(), NOW).transfer_id
        _force_state(store, tid, start)
        legal = target in TRANSITIONS[start]
        assert store.transition_transfer(tid, target, NOW + 1, failure="x: y") is legal
        got = store.get_transfer(tid)
        assert got is not None
        assert got.state == (target if legal else start)
        if legal and target == FAILED:
            assert got.failure == "x: y"
        if legal and target == ACCEPTED:
            assert got.accepted_at == NOW + 1


def test_happy_path_stamps_each_state(tmp_path: Path) -> None:
    with Store(tmp_path / "db") as store:
        tid = store.create_transfer(_transfer(), NOW).transfer_id
        assert store.transition_transfer(tid, OPENED, NOW + 1)
        assert store.note_transfer(tid, NOW + 2, launcher="iterm_api", failure="hook: exit 1")
        assert store.transition_transfer(tid, ACCEPTED, NOW + 3)
        assert store.transition_transfer(tid, FINALIZED, NOW + 4)
        got = store.get_transfer(tid)
        assert got is not None
        assert (got.opened_at, got.accepted_at, got.finalized_at) == (NOW + 1, NOW + 3, NOW + 4)
        assert got.launcher == "iterm_api"
        assert not store.note_transfer(tid, NOW + 5, launcher="x")  # terminal: no notes
        assert store.active_transfer("src-1") is None


def test_note_launcher_fills_an_empty_launcher_on_a_finalized_row(tmp_path: Path) -> None:
    """tp#3396 B4 (debate D3): a launch that lost ``note_transfer`` to a fast finalize still
    records where it landed; state and ``updated_at`` stay, a set launcher is kept."""
    with Store(tmp_path / "db") as store:
        tid = store.create_transfer(_transfer(), NOW).transfer_id
        assert store.transition_transfer(tid, OPENED, NOW)
        assert store.transition_transfer(tid, ACCEPTED, NOW + 1)
        assert store.transition_transfer(tid, FINALIZED, NOW + 2)
        assert not store.note_transfer(tid, NOW + 3, launcher="tmux")  # finalized: refused
        before = store.get_transfer(tid)
        assert before is not None and before.launcher == ""
        assert store.note_launcher(tid, "tmux")
        after = store.get_transfer(tid)
        assert after is not None and after.launcher == "tmux"
        assert (after.state, after.updated_at) == (FINALIZED, before.updated_at)
        assert not store.note_launcher(tid, "ghostty")  # never overwrites
        again = store.get_transfer(tid)
        assert again is not None and again.launcher == "tmux"
        assert not store.note_launcher("t-missing", "tmux")


def test_one_active_transfer_per_source(tmp_path: Path) -> None:
    with Store(tmp_path / "db") as store:
        first = store.create_transfer(_transfer(), NOW)
        with pytest.raises(TransferConflict):
            store.create_transfer(_transfer(), NOW)
        store.create_transfer(_transfer("other-source"), NOW)  # another source is fine
        assert store.transition_transfer(first.transfer_id, FAILED, NOW, failure="launch: x")
        again = store.create_transfer(_transfer(), NOW)  # failed is not active any more
        assert again.state == PREPARED


def test_concurrent_cas_has_exactly_one_winner(tmp_path: Path) -> None:
    """Two processes racing ``opened → accepted`` (and one ``→ failed``): one wins."""
    path = tmp_path / "db"
    with Store(path) as store:
        tid = store.create_transfer(_transfer(), NOW).transfer_id
        assert store.transition_transfer(tid, OPENED, NOW)
    barrier = threading.Barrier(3)
    results: dict[str, bool] = {}

    def race(name: str, target: str) -> None:
        with Store(path, check_same_thread=False) as store:
            barrier.wait()
            results[name] = store.transition_transfer(tid, target, NOW + 1, failure="f: x")

    threads = [
        threading.Thread(target=race, args=("a", ACCEPTED)),
        threading.Thread(target=race, args=("b", ACCEPTED)),
        threading.Thread(target=race, args=("c", FAILED)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(results.values()) == 1


def test_lineage_marks_both_sides(tmp_path: Path) -> None:
    with Store(tmp_path / "db") as store:
        store.ensure("old", cwd="/repo")
        store.ensure("new", cwd="/repo")
        store.set_handoff_lineage("old", "new", NOW)
        old, new = store.get("old"), store.get("new")
        assert old is not None and new is not None
        assert old.handed_off_to == "new" and old.status == Status.HANDED_OFF.value
        assert new.handed_off_from == "old" and new.handed_off_to is None


def _live(raw: str, alive: bool = True) -> LiveSession:
    return LiveSession(session_id="old", cwd="/repo", pid=1, alive=alive, raw_status=raw)


def test_derive_status_handed_off_is_terminal_unless_mid_turn() -> None:
    stored = Session(session_id="old", handed_off_to="new-session-id")
    assert derive_status(None, stored) is Status.HANDED_OFF
    assert derive_status(_live("idle"), stored) is Status.HANDED_OFF
    assert derive_status(_live("idle"), stored, halted=True) is Status.HANDED_OFF
    assert derive_status(_live("busy"), stored) is Status.WORKING
    assert derive_status(_live("idle"), Session(session_id="old")) is Status.IDLE


def test_handoff_marker_is_fixed_width() -> None:
    assert handoff_marker(Session(session_id="x")) == ""
    long = handoff_marker(Session(session_id="x", handed_off_to="0123456789abcdef"))
    short = handoff_marker(Session(session_id="x", handed_off_to="abc"))
    assert long == "⇢ 01234567"
    assert len(long) == len(short) == HANDOFF_MARKER_WIDTH


def test_ls_row_keeps_one_offset_across_statuses() -> None:
    """A handed-off row's columns sit where a parked / live row's do; the marker is on ↳."""
    handed = Session(session_id="s1", cwd="/repo", aim="a", handed_off_to="feedbeef0000")
    plain = Session(session_id="s1", cwd="/repo", aim="a")
    lines = {
        status: ls_view._render_row(  # noqa: SLF001
            Row(handed if status is Status.HANDED_OFF else plain, None, status, 0, 0),
            enabled=False,
            warn_days=2,
            aim_threshold=50,
        )
        for status in (Status.HANDED_OFF, Status.PARKED, Status.IDLE, Status.DONE)
    }
    offsets = {status: line[0].index("/repo") for status, line in lines.items()}
    assert len(set(offsets.values())) == 1, offsets
    assert "⇢ feedbeef handed off" in lines[Status.HANDED_OFF][1]
    assert "⇢" not in lines[Status.PARKED][1]


def test_closed_status_keeps_handed_off_terminal() -> None:
    from command_center.models import closed_status

    assert closed_status(Session(session_id="x", handed_off_to="y")) is Status.HANDED_OFF
    assert closed_status(Session(session_id="x", handed_off_to="y"), done=True) is Status.DONE
    assert closed_status(Session(session_id="x")) is Status.PARKED


def test_migration_adds_the_nullable_facts_snapshot_column_to_an_existing_db(
    tmp_path: Path,
) -> None:
    """A transfers table from before B5 gains ``facts_snapshot``; old rows read as ""."""
    path = tmp_path / "pre-b5.db"
    with Store(path) as store:
        store.ensure("s1", cwd="/repo")
        store.create_transfer(_transfer("s1", transfer_id="told"), NOW)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE transfers DROP COLUMN facts_snapshot")
    conn.commit()
    conn.close()
    with Store(path) as store:  # reopening runs the additive migration
        cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(transfers)")}
        assert "facts_snapshot" in cols
        old = store.get_transfer("told")
        assert old is not None and old.facts_snapshot == ""
        store.transition_transfer("told", "failed", NOW, failure="x")
        new = store.create_transfer(
            _transfer("s1", transfer_id="tnew", facts_snapshot="ab" * 32), NOW
        )
        assert new.facts_snapshot == "ab" * 32
    with Store(path) as store:  # a second open (a peer's migration) is a no-op
        got = store.get_transfer("tnew")
        assert got is not None and got.facts_snapshot == "ab" * 32
        assert "facts_snapshot" not in got.snapshot()  # not part of the retry-match fields


def test_record_orphaned_stamps_only_a_failed_row_with_a_target_once(tmp_path: Path) -> None:
    """tp#2326 D6: a CAS on ``failed``, a target and an unset stamp; a second call is
    ``False`` and keeps the first stamp; ``opened``/``finalized`` rows are never stamped."""
    with Store(tmp_path / "db") as store:
        failed = store.create_transfer(_transfer("s-failed"), NOW).transfer_id
        assert store.transition_transfer(failed, FAILED, NOW, failure="aborted: x")
        assert store.record_orphaned(failed, NOW + 1) is True
        assert store.record_orphaned(failed, NOW + 2) is False
        got = store.get_transfer(failed)
        assert got is not None and got.accept_refused_at == NOW + 1
        assert [t.transfer_id for t in store.orphan_close_candidates()] == [failed]

        no_target = store.create_transfer(_transfer("s-none", target_session=""), NOW)
        assert store.transition_transfer(no_target.transfer_id, FAILED, NOW, failure="x: y")
        assert store.record_orphaned(no_target.transfer_id, NOW + 1) is False

        opened = store.create_transfer(_transfer("s-opened"), NOW).transfer_id
        assert store.transition_transfer(opened, OPENED, NOW)
        finalized = store.create_transfer(_transfer("s-final"), NOW).transfer_id
        _force_state(store, finalized, FINALIZED)
        for tid in (opened, finalized, no_target.transfer_id):
            assert store.record_orphaned(tid, NOW + 3) is False
            row = store.get_transfer(tid)
            assert row is not None and row.accept_refused_at == 0
        assert store.record_orphaned("no-such-transfer", NOW) is False
        assert [t.transfer_id for t in store.orphan_close_candidates()] == [failed]


# ------------------------------------------------- the deferred transfer (tp#3247 B5a)

GEN = "gen-1"


def _receipt(transfer: Transfer, **kw: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "generation": GEN,
        "source_session": transfer.source_session,
        "pid": 4242,
        "process_start": "Thu Dec 10 01:00:00 2026",
        "payload_digest": transfer.prompt_sha256,
    }
    doc.update(kw)
    return doc


def _deferred(store: Store, source: str = "src-1", key: str = f"{GEN}:src-1") -> Transfer:
    return store.create_transfer(
        _transfer(source, prep_key=key, park_generation=GEN), NOW, state=DEFERRED
    )


def test_deferred_create_by_key_and_exclusivity(tmp_path: Path) -> None:
    """A deferred transfer is found by its key, counts in source exclusivity both ways and
    is no ``active_transfer`` (nothing launches it)."""
    with Store(tmp_path / "db") as store:
        got = _deferred(store)
        assert got.state == DEFERRED and got.prep_key == f"{GEN}:src-1"
        assert store.transfer_by_key(f"{GEN}:src-1") == got
        assert store.transfer_by_key("nope") is None and store.transfer_by_key("") is None
        assert store.deferred_transfer("src-1") == got
        assert store.active_transfer("src-1") is None
        with pytest.raises(TransferConflict):  # an ordinary prepared one is refused
            store.create_transfer(_transfer(), NOW)
        with pytest.raises(TransferConflict):  # the same key twice, even for another source
            _deferred(store, "src-2", f"{GEN}:src-1")
        with pytest.raises(ValueError):
            store.create_transfer(_transfer("src-3"), NOW, state=OPENED)
        assert store.transition_transfer(got.transfer_id, FAILED, NOW, failure="aborted: x")
        assert store.create_transfer(_transfer(), NOW).state == PREPARED  # released


def test_deferred_is_never_a_dead_transfer_candidate(tmp_path: Path) -> None:
    """The daemon's timeout scan never sees a deferred/authorized transfer, and a launched
    one is timed from its authorization/launch, never from ``created_at``."""
    with Store(tmp_path / "db") as store:
        old = store.create_transfer(_transfer("src-old"), NOW - 36_000_000)
        deferred = _deferred(store)
        store.conn.execute(  # created ten hours ago, like a park before a delayed login
            "UPDATE transfers SET created_at = ? WHERE transfer_id = ?",
            (NOW - 36_000_000, deferred.transfer_id),
        )
        store.conn.commit()
        assert [t.transfer_id for t in store.dead_transfer_candidates(NOW)] == [old.transfer_id]
        assert store.authorize_transfer(deferred.transfer_id, GEN, _receipt(deferred), NOW) == ""
        assert [t.transfer_id for t in store.dead_transfer_candidates(NOW)] == [old.transfer_id]
        assert store.transition_transfer(deferred.transfer_id, PREPARED, NOW + 5)
        launched = store.get_transfer(deferred.transfer_id)
        assert launched is not None and launched.launch_at == NOW + 5
        assert launched.clock_start == NOW + 5
        before = NOW + 5 - 120_000  # the sweep's cutoff: now - LAUNCH_GRACE_S
        assert [t.transfer_id for t in store.dead_transfer_candidates(before)] == [old.transfer_id]
        assert [t.transfer_id for t in store.dead_transfer_candidates(NOW + 5)] == sorted(
            [old.transfer_id, launched.transfer_id]
        )


@pytest.mark.parametrize(
    ("generation", "change", "why"),
    [
        ("gen-2", {}, "park generation"),
        (GEN, {"generation": "gen-2"}, "another park generation"),
        (GEN, {"source_session": "src-9"}, "another source session"),
        (GEN, {"pid": 0}, "no process id"),
        (GEN, {"process_start": ""}, "no process start"),
        (GEN, {"payload_digest": "cd" * 32}, "another handoff payload"),
        (GEN, {"pid": None}, "no process id"),
    ],
)
def test_authorize_refuses_a_wrong_generation_or_receipt(
    tmp_path: Path, generation: str, change: dict[str, object], why: str
) -> None:
    with Store(tmp_path / "db") as store:
        deferred = _deferred(store)
        problem = store.authorize_transfer(
            deferred.transfer_id, generation, _receipt(deferred, **change), NOW
        )
        assert why in problem
        got = store.get_transfer(deferred.transfer_id)
        assert got is not None and got.state == DEFERRED and got.authorized_at == 0


def test_authorize_needs_every_receipt_key_and_is_idempotent(tmp_path: Path) -> None:
    with Store(tmp_path / "db") as store:
        deferred = _deferred(store)
        receipt = _receipt(deferred)
        del receipt["pid"]
        assert "lacks pid" in store.authorize_transfer(deferred.transfer_id, GEN, receipt, NOW)
        good = _receipt(deferred)
        assert store.authorize_transfer(deferred.transfer_id, GEN, good, NOW) == ""
        assert store.authorize_transfer(deferred.transfer_id, GEN, good, NOW + 9) == ""
        got = store.get_transfer(deferred.transfer_id)
        assert got is not None and got.state == AUTHORIZED and got.authorized_at == NOW
        assert got.exit_receipt and '"pid":4242' in got.exit_receipt
        other = _receipt(deferred, pid=99)
        assert "not deferred" in store.authorize_transfer(deferred.transfer_id, GEN, other, NOW)
        assert "no such" in store.authorize_transfer("t-missing", GEN, good, NOW)
        ordinary = store.create_transfer(_transfer("src-2"), NOW)
        assert "not deferred" in store.authorize_transfer(
            ordinary.transfer_id, GEN, _receipt(ordinary), NOW
        )


def test_deferred_abort_releases_the_await_reservation(tmp_path: Path) -> None:
    """The source's await group is reserved by the deferred transfer (held back from the
    source) and goes back to it when the transfer fails."""
    with Store(tmp_path / "db") as store:
        store.ensure("src-1", cwd="/repo")
        gid = store.arm_await(
            "src-1",
            config_dir="/acct",
            cwd="/repo",
            no_codex=False,
            prompt_template="got {event}",
            until_epoch=NOW // 1000 + 3600,
            sources=[SourceSpec(kind="zoho-reply", spec={"schema_version": 1}, watermark="w")],
            now=NOW // 1000,
        )
        deferred = _deferred(store)
        assert [g.id for g in store.reserved_awaits(deferred.transfer_id)] == [gid]
        assert store.transition_transfer(deferred.transfer_id, FAILED, NOW, failure="aborted: x")
        assert store.reserved_awaits(deferred.transfer_id) == []


def test_reboot_reservation_release_rides_on_the_failed_cas(tmp_path: Path) -> None:
    """tp#3247 B5i: the intent row marks a managed reservation; the ``failed`` CAS enqueues
    its release in the same transaction, an accept consumes it, a lost CAS leaves it."""
    with Store(tmp_path / "s.db") as store:
        first = store.create_transfer(_transfer("src-1", park_generation=GEN), NOW, state=DEFERRED)
        second = store.create_transfer(_transfer("src-2"), NOW)
        plain = store.create_transfer(_transfer("src-3"), NOW)
        for t in (first, second):
            got = store.record_reservation_intent(
                t.transfer_id, t.source_session, "tgt-1", GEN, "clean", NOW
            )
            assert got.state == "intent" and got.release_state == ""
        assert store.transition_transfer(first.transfer_id, FAILED, NOW + 1, failure="x")
        queued = store.reboot_reservation(first.transfer_id)
        assert queued is not None and queued.release_state == "pending"
        assert not store.transition_transfer(first.transfer_id, FAILED, NOW + 2)  # lost CAS
        assert store.accept_transfer(second.transfer_id, NOW + 3) is not None
        consumed = store.reboot_reservation(second.transfer_id)
        assert consumed is not None and consumed.release_state == "consumed"
        assert store.transition_transfer(plain.transfer_id, FAILED, NOW + 4)
        assert store.reboot_reservation(plain.transfer_id) is None  # never a managed one
        late = store.record_reservation_intent(
            first.transfer_id, "src-1", "tgt-1", GEN, "clean", NOW + 5
        )
        assert late.release_state == "pending"  # idempotent, still queued
        due = store.pending_reservation_releases(NOW + 6, 10)
        assert [r.transfer_id for r in due] == [first.transfer_id]
        assert store.enqueue_terminal_release(second.transfer_id, ACCEPTED, NOW) == "consumed"


def test_reservation_intent_on_an_already_failed_transfer_is_queued_at_once(
    tmp_path: Path,
) -> None:
    with Store(tmp_path / "s.db") as store:
        t = store.create_transfer(_transfer("src-1"), NOW, state=DEFERRED)
        assert store.transition_transfer(t.transfer_id, FAILED, NOW, failure="aborted")
        got = store.record_reservation_intent(t.transfer_id, "src-1", "tgt-1", GEN, "clean", NOW)
        assert got.release_state == "pending"
        other = store.create_transfer(_transfer("src-2"), NOW, state=DEFERRED)
        store.record_reservation_intent(other.transfer_id, "src-2", "tgt-1", GEN, "salvage", NOW)
        assert store.enqueue_terminal_release(other.transfer_id, DEFERRED, NOW) == "retained"
        assert store.enqueue_terminal_release(other.transfer_id, "", NOW) == "pending"


def test_an_unhooked_abort_and_the_hooks_phase_exclude_each_other(tmp_path: Path) -> None:
    """A planned-break refusal must never fail a transfer whose accept may already have moved
    ownership (tp#3656): the two CASes have one winner, in either order."""
    fields = {"origin": "break", "break_policy": "/p.json", "break_anchor": "u1"}
    with Store(tmp_path / "s.db") as store:
        first = store.create_transfer(_transfer("a", **fields), NOW)
        second = store.create_transfer(_transfer("b", target_session="tgt-2", **fields), NOW)
        stored = store.get_transfer(first.transfer_id)
        assert stored is not None
        assert {name: getattr(stored, name) for name in fields} == fields

        assert store.begin_accept_hooks(first.transfer_id, NOW)
        assert not store.begin_accept_hooks(first.transfer_id, NOW)
        assert not store.transition_transfer(first.transfer_id, FAILED, NOW, unhooked=True)
        assert store.transition_transfer(first.transfer_id, OPENED, NOW)
        assert store.transition_transfer(first.transfer_id, ACCEPTED, NOW)

        assert store.transition_transfer(second.transfer_id, FAILED, NOW, unhooked=True)
        assert not store.begin_accept_hooks(second.transfer_id, NOW)


# ------------------------------------------------- a launch nobody claimed


def _launched(store: Store, state: str) -> Transfer:
    """A stored handoff launched from ``authorized`` into *state*, its draft unclaimed."""
    got = _deferred(store)
    tid = got.transfer_id
    assert store.authorize_transfer(tid, GEN, _receipt(got), NOW) == ""
    assert store.transition_transfer(tid, PREPARED, NOW + 1)
    store.create_draft(got.target_session, "/repo", "aim")
    if state == OPENED:
        assert store.note_transfer(tid, NOW + 2, launcher="iterm_api")
        assert store.transition_transfer(tid, OPENED, NOW + 2)
    return _read(store, tid)


def _read(store: Store, transfer_id: str) -> Transfer:
    got = store.get_transfer(transfer_id)
    assert got is not None
    return got


@pytest.mark.parametrize("state", [PREPARED, OPENED])
def test_an_unclaimed_launch_waits_again_with_its_reservations(tmp_path: Path, state: str) -> None:
    """The handoff of a launch nobody claimed was lost with its reservations; and the next
    launch must not be judged by the clock of the old one."""
    with Store(tmp_path / "db") as store:
        store.ensure("src-1", cwd="/repo")
        gid = store.arm_await(
            "src-1",
            config_dir="/acct",
            cwd="/repo",
            no_codex=False,
            prompt_template="got {event}",
            until_epoch=NOW // 1000 + 3600,
            sources=[SourceSpec(kind="zoho-reply", spec={"schema_version": 1}, watermark="w")],
            now=NOW // 1000,
        )
        seen = _launched(store, state)
        tid = seen.transfer_id
        store.record_reservation_intent(tid, "src-1", "tgt-1", GEN, "clean", NOW)
        store.set_reservation_result(tid, "reserved", NOW, reserved_at="a", expires="b")
        kept = store.reboot_reservation(tid)
        assert store.wait_again(seen, NOW + 3)
        got = _read(store, tid)
        assert (got.state, got.failure) == (AUTHORIZED, UNCLAIMED_NOTE)
        assert (got.opened_at, got.launcher, got.target_session) == (0, "", "tgt-1")
        assert [g.id for g in store.reserved_awaits(tid)] == [gid]
        assert store.reboot_reservation(tid) == kept
        assert not store.claim_draft("tgt-1")  # a late start-job
        assert not store.wait_again(got, NOW + 4)  # it waits already
        assert not store.restore_withdrawn_draft("tgt-1")  # only a launch brings it back
        assert store.transition_transfer(tid, PREPARED, NOW + 5)
        assert store.restore_withdrawn_draft("tgt-1")
        assert not store.wait_again(seen, NOW + 6)  # judged before this launch
        assert store.claim_draft("tgt-1") and not store.claim_draft("tgt-1")


def test_wait_again_leaves_a_claimed_a_driven_and_a_normal_transfer(tmp_path: Path) -> None:
    """Only a launch from ``authorized`` that nobody claimed and nobody drives goes back."""
    with Store(tmp_path / "db") as store:
        relay = store.create_transfer(_transfer("src-2", target_session="tgt-2"), NOW)
        store.create_draft("tgt-2", "/repo", "aim")
        assert not store.wait_again(relay, NOW)
        assert store.claim_draft("tgt-2")
        seen = _launched(store, OPENED)
        assert store.heartbeat_transfer(seen.transfer_id, 7, NOW + 3)
        assert not store.wait_again(seen, NOW + 4)  # a second launch drives it since
        driven = _read(store, seen.transfer_id)
        assert store.claim_draft("tgt-1")
        claimed = _read(store, seen.transfer_id)
        assert not store.wait_again(driven, NOW + 5) and not store.wait_again(claimed, NOW + 5)
        assert _read(store, seen.transfer_id) == claimed and claimed.state == OPENED
        row = store.get("tgt-1")
        assert row is not None and not row.archived and not row.draft


def test_wait_again_and_a_concurrent_claim_have_one_winner(tmp_path: Path) -> None:
    """A claim between the withdraw and the state change would start a session whose
    handoff waits for a second one."""
    path = tmp_path / "db"
    with Store(path) as store:
        seen = _launched(store, OPENED)
    barrier = threading.Barrier(2)
    won: dict[str, bool] = {}

    def race(name: str) -> None:
        with Store(path, check_same_thread=False) as store:
            barrier.wait()
            if name == "claim":
                won[name] = store.claim_draft("tgt-1")
            else:
                won[name] = store.wait_again(seen, NOW + 3)

    threads = [threading.Thread(target=race, args=(name,)) for name in ("claim", "wait")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert won["claim"] != won["wait"]
    with Store(path) as store:
        assert _read(store, seen.transfer_id).state == (OPENED if won["claim"] else AUTHORIZED)
