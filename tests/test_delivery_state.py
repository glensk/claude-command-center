"""The delivery state machine (``ccc delivery -i ID -j``): FIFO, duplicates, terminal states."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from bridgestub import (
    PID,
    SID,
    World,
    answer,
    ask,
    dequeue,
    enqueue,
    question,
    queued,
    run_cli,
    task_notice,
    turn_end,
    user,
)

from command_center import bridge_delivery
from command_center.adapters import claude_bridge as cb
from command_center.bridge_store import Delivery
from command_center.store import Store

HOUR_MS = 3600 * 1000


def _send(world: World, mp: pytest.MonkeyPatch, cap: pytest.CaptureFixture[str], text: str) -> str:
    _code, env, _err = run_cli(mp, cap, world, ["send", "-s", SID, "-j"], stdin=text)
    assert env is not None and env["data"] is not None, env
    return str(env["data"]["delivery_id"])


def _state(world: World, mp: pytest.MonkeyPatch, cap: pytest.CaptureFixture[str], did: str) -> str:
    code, env, _err = run_cli(mp, cap, world, ["delivery", "-i", did, "-j"])
    assert code == 0 and env is not None and env["ok"] is True, env
    return str(env["data"]["state"])


def _events(world: World) -> list[Any]:
    with Store(world.db) as store:
        return store.events_after(0)


@pytest.fixture(name="busy")
def busy_world(tmp_path: Path) -> World:
    world = World(tmp_path, status="busy")
    world.write(user("long running job"))
    world.on_text = lambda w, text: w.write(enqueue(text))
    return world


def test_idle_delivery_completes_at_the_first_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.write(user("old"), *turn_end())
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "do it")
    assert _state(world, monkeypatch, capsys, did) == "accepted"
    world.write(*turn_end("did it"))
    assert _state(world, monkeypatch, capsys, did) == "completed"
    assert _events(world) == []  # successes are silent


def test_busy_delivery_waits_for_its_own_turn(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    did = _send(busy, monkeypatch, capsys, "next task")
    busy.write(*turn_end("the long job is done"))  # the CURRENT turn, not ours
    assert _state(busy, monkeypatch, capsys, did) == "accepted"
    busy.write(dequeue(), user("next task"))
    assert _state(busy, monkeypatch, capsys, did) == "accepted"
    busy.write(*turn_end("next task done"))
    assert _state(busy, monkeypatch, capsys, did) == "completed"


def test_prompt_absorbed_mid_turn_completes_with_that_turn(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    did = _send(busy, monkeypatch, capsys, "also check the logs")
    busy.write({"type": "queue-operation", "operation": "remove"}, queued("also check the logs"))
    busy.write(*turn_end())
    assert _state(busy, monkeypatch, capsys, did) == "completed"


def test_fifo_order_of_two_queued_prompts(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _send(busy, monkeypatch, capsys, "first")
    second = _send(busy, monkeypatch, capsys, "second")
    busy.write(*turn_end(), dequeue(), user("first"), *turn_end())
    assert _state(busy, monkeypatch, capsys, first) == "completed"
    assert _state(busy, monkeypatch, capsys, second) == "accepted"
    busy.write(dequeue(), user("second"), *turn_end())
    assert _state(busy, monkeypatch, capsys, second) == "completed"


def test_duplicate_messages_claim_records_in_order(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _send(busy, monkeypatch, capsys, "same text")
    second = _send(busy, monkeypatch, capsys, "same text")
    with Store(busy.db) as store:
        d1, d2 = store.deliveries_for(SID)
    assert {d1.delivery_id, d2.delivery_id} == {first, second}
    assert d1.matched_offset != d2.matched_offset  # each claimed its own enqueue
    busy.write(*turn_end(), dequeue(), user("same text"), *turn_end())
    assert _state(busy, monkeypatch, capsys, first) == "completed"
    assert _state(busy, monkeypatch, capsys, second) == "accepted"
    busy.write(dequeue(), user("same text"), *turn_end())
    assert _state(busy, monkeypatch, capsys, second) == "completed"


def test_interleaved_manual_prompt_does_not_complete_the_delivery(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    did = _send(busy, monkeypatch, capsys, "voice prompt")
    busy.write(*turn_end(), user("typed by hand"), task_notice(), *turn_end())
    assert _state(busy, monkeypatch, capsys, did) == "accepted"
    busy.write(dequeue(), user("voice prompt"), *turn_end())
    assert _state(busy, monkeypatch, capsys, did) == "completed"


def test_needs_input_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "set it up")
    world.write(ask("toolu_q", [question("Which?", ["a", "b"])]))
    assert _state(world, monkeypatch, capsys, did) == "needs_input"
    assert _state(world, monkeypatch, capsys, did) == "needs_input"
    run_cli(monkeypatch, capsys, world, ["events", "-j"])
    events = _events(world)
    assert [e.kind for e in events] == ["needs_input"]
    assert events[0].detail_obj()["delivery_id"] == did


def test_answered_question_then_turn_end_is_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "set it up")
    q = [question("Which?", ["a", "b"])]
    world.write(ask("toolu_q", q), answer("toolu_q", q, {"Which?": "a"}), *turn_end())
    assert _state(world, monkeypatch, capsys, did) == "completed"


def test_process_death_fails_the_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    world.registered = False
    # process-death evidence: the claude pid is gone from a readable ps table too (B10)
    world.ps_queue = [{pid: row for pid, row in world.table().items() if pid != PID}]
    assert _state(world, monkeypatch, capsys, did) == "failed"
    (event,) = _events(world)
    assert event.kind == "delivery_failed"
    assert event.detail_obj() == {"delivery_id": did, "state": "failed", "reason": "process_exited"}


def test_completion_wins_over_a_later_process_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    world.write(*turn_end())
    world.registered = False
    assert _state(world, monkeypatch, capsys, did) == "completed"


def test_stop_failure_after_the_anchor_fails_the_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    with Store(world.db) as store:
        store.add_event("stop_failure", SID, world.clock_ms + 5, {"error": "overloaded"})
    assert _state(world, monkeypatch, capsys, did) == "failed"
    kinds = [e.kind for e in _events(world)]
    assert kinds == ["stop_failure", "delivery_failed"]


def test_no_stop_within_six_hours_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    world.clock_ms += 5 * HOUR_MS
    assert _state(world, monkeypatch, capsys, did) == "accepted"
    world.clock_ms += 2 * HOUR_MS
    assert _state(world, monkeypatch, capsys, did) == "timed_out"
    (event,) = _events(world)
    assert event.kind == "delivery_failed" and event.detail_obj()["state"] == "timed_out"


def test_unknown_delivery_is_promoted_by_later_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.send_result = ("", "partial")
    did = _send(world, monkeypatch, capsys, "late text")
    assert _state(world, monkeypatch, capsys, did) == "unknown"
    world.write(user("late text"))
    assert _state(world, monkeypatch, capsys, did) == "accepted"
    world.write(*turn_end())
    assert _state(world, monkeypatch, capsys, did) == "completed"


def test_earlier_unknown_delivery_claims_the_first_identical_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, status="busy")
    world.write(user("job"))
    world.send_result = ("", "partial")
    first = _send(world, monkeypatch, capsys, "again")  # unknown: no record yet
    world.send_result = ("python-api", "sent")
    world.on_text = lambda w, text: w.write(enqueue(text), enqueue(text))
    second = _send(world, monkeypatch, capsys, "again")
    with Store(world.db) as store:
        rows = {d.delivery_id: d for d in store.deliveries_for(SID)}
    assert rows[second].state == "accepted"
    assert _state(world, monkeypatch, capsys, first) == "accepted"
    assert rows[second].matched_offset > 0
    with Store(world.db) as store:
        rows = {d.delivery_id: d for d in store.deliveries_for(SID)}
    assert rows[first].matched_offset < rows[second].matched_offset  # FIFO


def test_stale_sending_row_becomes_unknown(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.write(user("x"))
    size = world.transcript.stat().st_size
    with Store(world.db) as store:
        store.insert_delivery(
            bridge_delivery.Delivery(
                delivery_id="d-stale",
                session_id=SID,
                transcript_path=str(world.transcript),
                transcript_inode=world.transcript.stat().st_ino,
                anchor_offset=size,
                content_sha="0" * 64,
                state="sending",
                created_at=world.clock_ms - 2 * bridge_delivery.SENDING_STALE_MS,
            )
        )
        changes = bridge_delivery.advance_all(store, world.deps())
        stale = store.get_delivery("d-stale")
        assert not changes and stale is not None and stale.state == "unknown"


def test_replaced_transcript_fails_the_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    world.transcript.unlink()
    world.transcript.write_text("", encoding="utf-8")  # new inode
    assert _state(world, monkeypatch, capsys, did) == "failed"


def test_unknown_delivery_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    code, env, _err = run_cli(monkeypatch, capsys, world, ["delivery", "-i", "nope", "-j"])
    assert code == 1 and env is not None and env["error"]["code"] == "unknown_delivery"


# --------------------------------------------------------------------------- positive consume
# A queued (``enqueue``) delivery is consumed ONLY by a later record carrying its own text
# (same sha under ccc-text-sha-v1, raw or flattened). No FIFO fallback: a bare ``remove`` /
# ``dequeue`` never says which queued message was drained.


def _absorbing(text: str) -> dict[str, Any]:
    """The full shape Claude Code writes when a prompt queued mid-turn is absorbed into the
    running turn (de-personalised: fake user, ids and timestamps)."""
    return {
        "parentUuid": "00000000-0000-4000-8000-0000000000a1",
        "isSidechain": False,
        "attachment": {
            "type": "queued_command",
            "prompt": text,
            "source_uuid": "00000000-0000-4000-8000-0000000000a2",
            "delivery_id": "00000000-0000-4000-8000-0000000000a3",
            "commandMode": "prompt",
            "origin": {"kind": "human"},
            "timestamp": "2026-01-01T00:00:00.000Z",
            "humanTurn": True,
        },
        "type": "attachment",
        "uuid": "00000000-0000-4000-8000-0000000000a4",
        "timestamp": "2026-01-01T00:00:00.000Z",
        "rendered": [],
        "renderedRole": "system",
        "session_id": SID,
        "userType": "external",
        "entrypoint": "cli",
        "cwd": "/Users/alice",
        "sessionId": SID,
        "version": "2.0.0",
        "gitBranch": "",
    }


def _located(*records: dict[str, Any], base: int = 1000) -> list[cb.Located]:
    return [cb.Located(base + 100 * i, base + 100 * i + 99, r) for i, r in enumerate(records)]


def _queued_delivery(did: str, text: str, matched_offset: int, **extra: Any) -> Delivery:
    """An ``accepted`` delivery whose enqueue was matched and not yet consumed."""
    return Delivery(
        delivery_id=did,
        session_id=SID,
        anchor_offset=extra.pop("anchor_offset", 0),
        content_sha=cb.text_sha(text),
        state="accepted",
        matched_kind=cb.KIND_ENQUEUE,
        matched_offset=matched_offset,
        **extra,
    )


def test_absorbing_record_shape_consumes_its_queued_delivery() -> None:
    text = "please relay the card\nsecond line"
    located = _located(enqueue(text), _absorbing(text))
    d = _queued_delivery("d-q", text, located[0].start)
    a = bridge_delivery.assign([d], located)["d-q"]
    assert a.consumed is located[1]


def test_absorbing_record_in_flattened_form_consumes_via_alt_sha() -> None:
    text = "line one\nline two"
    flat = "line one line two"
    located = _located(enqueue(flat), _absorbing(flat))
    d = _queued_delivery("d-q", text, located[0].start, alt_sha=cb.text_sha(flat))
    a = bridge_delivery.assign([d], located)["d-q"]
    assert a.consumed is located[1]


def test_two_queued_deliveries_one_absorbing_record_consumes_only_the_match() -> None:
    located = _located(
        enqueue("first queued"), enqueue("second queued"), _absorbing("second queued")
    )
    first = _queued_delivery("d-1", "first queued", located[0].start)
    second = _queued_delivery("d-2", "second queued", located[1].start)
    out = bridge_delivery.assign([first, second], located)
    assert out["d-1"].consumed is None  # never the "next queued command"
    assert out["d-2"].consumed is located[2]


def test_bare_dequeue_or_remove_consumes_nothing() -> None:
    located = _located(
        enqueue("queued text"),
        dequeue(),
        {"type": "queue-operation", "operation": "remove"},
        _absorbing("some other text"),
        user("typed by hand"),
    )
    d = _queued_delivery("d-q", "queued text", located[0].start)
    assert bridge_delivery.assign([d], located)["d-q"].consumed is None


def test_stuck_queued_delivery_is_consumed_and_completed_by_a_later_advance(
    tmp_path: Path,
) -> None:
    """A row accepted on its enqueue while nothing advanced it: the absorbing record and
    the turn end are already on disk; one later pass, through a symlinked projects
    directory, consumes it at its own record and completes it."""
    world = World(tmp_path, status="busy")
    world.write(user("long running job"))
    anchor = world.transcript.stat().st_size
    world.write(enqueue("queued while busy"), _absorbing("unrelated queued text"))
    absorb_at = world.transcript.stat().st_size
    world.write(_absorbing("queued while busy"), *turn_end())
    link = tmp_path / "linked-home"
    link.symlink_to(world.config_dir, target_is_directory=True)
    via_link = link / world.transcript.relative_to(world.config_dir)
    assert os.path.realpath(via_link) == os.path.realpath(world.transcript)
    with Store(world.db) as store:
        store.insert_delivery(
            _queued_delivery(
                "d-stuck",
                "queued while busy",
                anchor,
                transcript_path=str(via_link),
                transcript_inode=world.transcript.stat().st_ino,
                created_at=world.clock_ms - 60_000,
                accepted_at=world.clock_ms - 59_000,
            )
        )
        changes = bridge_delivery.advance_all(store, world.deps())
        row = store.get_delivery("d-stuck")
    assert changes == [("d-stuck", "completed")]
    assert row is not None and row.consumed_offset == absorb_at and row.state == "completed"


# --------------------------------------------------------------------------- unattended safety
# tp#3135 B10: the engine must be safe to run without a caller watching — evidence and
# claims are scoped to the physical transcript file, writes revalidate the snapshot they
# were computed from, and a fresh sender owns its row.


def _write_to(path: Path, *records: dict[str, Any] | list[dict[str, Any]]) -> None:
    """Append *records* to *path* (a second transcript of the world's session)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for rec in records:
            for one in rec if isinstance(rec, list) else [rec]:
                handle.write(json.dumps(one) + "\n")


def _row(world: World, did: str) -> Delivery:
    with Store(world.db) as store:
        row = store.get_delivery(did)
    assert row is not None
    return row


def _other_transcript(world: World) -> Path:
    """The session's transcript under a second account's tree (a resume moved it)."""
    return world.config_dir.parent / "claude-two" / "projects" / "-repo" / f"{SID}.jsonl"


def test_offset_in_another_transcript_never_completes_a_delivery(tmp_path: Path) -> None:
    """O1: delivery A (transcript A) must not be consumed by an absorber of its text in
    transcript B, then completed by A's own turn end."""
    world = World(tmp_path, status="busy")
    world.write(enqueue("text for a"), *turn_end())
    other = _other_transcript(world)
    _write_to(other, {"type": "x"}, _absorbing("text for a"))
    with Store(world.db) as store:
        store.insert_delivery(
            _queued_delivery(
                "d-a",
                "text for a",
                0,
                transcript_path=str(world.transcript),
                transcript_inode=world.transcript.stat().st_ino,
                created_at=world.clock_ms - 60_000,
            )
        )
        store.insert_delivery(
            Delivery(
                delivery_id="d-b",
                session_id=SID,
                transcript_path=str(other),
                transcript_inode=other.stat().st_ino,
                anchor_offset=0,
                content_sha=cb.text_sha("x"),
                state="accepted",
                matched_kind=cb.KIND_USER,
                matched_offset=0,
                consumed_offset=0,
                created_at=world.clock_ms - 60_000,
            )
        )
        changes = bridge_delivery.advance_all(store, world.deps())
    assert ("d-a", "completed") not in changes
    row = _row(world, "d-a")
    assert row.state == "accepted" and row.consumed_offset == -1


def test_a_claim_in_another_transcript_does_not_block_this_one(tmp_path: Path) -> None:
    """O1: a terminal row of transcript B whose consumed offset equals the absorber's
    offset in A claims nothing in A."""
    world = World(tmp_path, status="busy")
    world.write(enqueue("text for a"))
    absorb_at = world.transcript.stat().st_size
    world.write(_absorbing("text for a"), *turn_end())
    other = _other_transcript(world)
    _write_to(other, {"type": "x"})
    with Store(world.db) as store:
        store.insert_delivery(
            _queued_delivery(
                "d-a",
                "text for a",
                0,
                transcript_path=str(world.transcript),
                transcript_inode=world.transcript.stat().st_ino,
                created_at=world.clock_ms - 60_000,
            )
        )
        store.insert_delivery(
            Delivery(
                delivery_id="d-done",
                session_id=SID,
                transcript_path=str(other),
                transcript_inode=other.stat().st_ino,
                content_sha=cb.text_sha("x"),
                state="completed",
                matched_kind=cb.KIND_USER,
                matched_offset=absorb_at,
                consumed_offset=absorb_at,
                created_at=world.clock_ms - 120_000,
            )
        )
        changes = bridge_delivery.advance_all(store, world.deps())
    assert changes == [("d-a", "completed")]
    assert _row(world, "d-a").consumed_offset == absorb_at


def test_two_symlink_aliases_of_one_transcript_coalesce(tmp_path: Path) -> None:
    """E1: rows reaching ONE file through two paths share its records and its claims:
    two identical queued messages each take their own absorber, in order."""
    world = World(tmp_path, status="busy")
    world.write(user("long running job"))
    first_at = world.transcript.stat().st_size
    world.write(enqueue("same text"))
    second_at = world.transcript.stat().st_size
    world.write(enqueue("same text"))
    absorb1 = world.transcript.stat().st_size
    world.write(_absorbing("same text"), *turn_end())
    absorb2 = world.transcript.stat().st_size
    world.write(_absorbing("same text"))
    link = tmp_path / "linked-home"
    link.symlink_to(world.config_dir, target_is_directory=True)
    via_link = link / world.transcript.relative_to(world.config_dir)
    inode = world.transcript.stat().st_ino
    with Store(world.db) as store:
        for did, path, matched in (
            ("d-1", via_link, first_at),
            ("d-2", world.transcript, second_at),
        ):
            store.insert_delivery(
                _queued_delivery(
                    did,
                    "same text",
                    matched,
                    anchor_offset=matched,
                    transcript_path=str(path),
                    transcript_inode=inode,
                    created_at=world.clock_ms - 60_000,
                )
            )
        changes = bridge_delivery.advance_all(store, world.deps())
    assert changes == [("d-1", "completed")]
    assert _row(world, "d-1").consumed_offset == absorb1
    second = _row(world, "d-2")
    assert second.state == "accepted" and second.consumed_offset == absorb2


def _queued_world(tmp_path: Path) -> tuple[World, int]:
    """A busy session with one accepted queued delivery ``d-q`` whose absorber is on disk
    (no turn end yet); returns the world and the absorber's offset."""
    world = World(tmp_path, status="busy")
    world.write(user("long running job"))
    anchor = world.transcript.stat().st_size
    world.write(enqueue("queued text"))
    absorb_at = world.transcript.stat().st_size
    world.write(_absorbing("queued text"))
    with Store(world.db) as store:
        store.insert_delivery(
            _queued_delivery(
                "d-q",
                "queued text",
                anchor,
                anchor_offset=anchor,
                transcript_path=str(world.transcript),
                transcript_inode=world.transcript.stat().st_ino,
                created_at=world.clock_ms - 60_000,
                updated_at=world.clock_ms - 60_000,
            )
        )
    return world, absorb_at


def test_stale_consumption_write_never_moves_updated_at_backwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O2: another connection publishes the same consumption (later clock) after this
    pass read its snapshot; this pass must not publish it again with an older time."""
    world, absorb_at = _queued_world(tmp_path)
    later = world.clock_ms + 5_000
    real_assign = bridge_delivery.assign
    calls: list[int] = []

    def _racing_assign(
        deliveries: list[Delivery], located: list[cb.Located]
    ) -> dict[str, bridge_delivery.Assignment]:
        calls.append(1)
        if len(calls) == 1:  # a peer (another `ccc events`) wins the race to the row
            with Store(world.db) as peer:
                assert peer.update_delivery(
                    "d-q", "accepted", consumed_offset=absorb_at, updated_at=later
                )
        return real_assign(deliveries, located)

    monkeypatch.setattr(bridge_delivery, "assign", _racing_assign)
    with Store(world.db) as store:
        bridge_delivery.advance_all(store, world.deps())
    row = _row(world, "d-q")
    assert row.consumed_offset == absorb_at and row.state == "accepted"
    assert row.updated_at == later  # never moved back to the stale pass's clock


def test_one_second_old_sending_row_survives_a_sweep_with_a_read_error(tmp_path: Path) -> None:
    """O3: the 60 s sender guard comes before ANY sweep transition — a transcript the
    sweep cannot use (here: another inode at the path) leaves a fresh row alone."""
    world = World(tmp_path)
    world.write(user("x"))
    with Store(world.db) as store:
        store.insert_delivery(
            Delivery(
                delivery_id="d-fresh",
                session_id=SID,
                transcript_path=str(world.transcript),
                transcript_inode=world.transcript.stat().st_ino + 1,
                anchor_offset=0,
                content_sha="0" * 64,
                state="sending",
                created_at=world.clock_ms - 1_000,
            )
        )
        changes = bridge_delivery.advance_all(store, world.deps())
    assert not changes
    assert _row(world, "d-fresh").state == "sending"
    assert _events(world) == []


def test_transient_read_error_leaves_the_row_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O3: an I/O error that is neither "missing" nor "replaced" defers the row."""
    world, _absorb_at = _queued_world(tmp_path)

    def _eio(*_args: Any, **_kw: Any) -> list[cb.Located]:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(cb, "read_appended", _eio)
    with Store(world.db) as store:
        changes = bridge_delivery.advance_all(store, world.deps())
    assert not changes
    assert _row(world, "d-q").state == "accepted"
    assert _events(world) == []


def test_missing_registry_entry_without_process_death_evidence_stays_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """O3: discovery skips an unreadable registry file silently; while ``ps`` still lists
    the session's pid, its absence from the registry is not a process exit."""
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    did = _send(world, monkeypatch, capsys, "work")
    world.registered = False  # the ps table still lists the claude pid
    assert _state(world, monkeypatch, capsys, did) == "accepted"
    world.ps_queue = [{}]  # an unreadable ps table is no evidence either
    assert _state(world, monkeypatch, capsys, did) == "accepted"
    assert _events(world) == []


def _live(world: World) -> dict[str, Any]:
    return {s.session_id: s for s in world.discover()}


def test_two_connections_one_consumption_the_loser_writes_nothing(tmp_path: Path) -> None:
    """E2: two writers plan the same consumption from one snapshot; the second commit
    finds the snapshot changed and writes nothing (its re-plan then has nothing to do)."""
    world, absorb_at = _queued_world(tmp_path)
    live = _live(world)
    with Store(world.db) as first, Store(world.db) as second:
        early = bridge_delivery.plan_session(first, SID, world.clock_ms, live)
        late = bridge_delivery.plan_session(second, SID, world.clock_ms + 5_000, live)
        assert early is not None and late is not None
        assert bridge_delivery.commit_plan(second, late)
        assert not bridge_delivery.commit_plan(first, early)
        again = bridge_delivery.plan_session(first, SID, world.clock_ms, live)
        assert again is not None and not again.writes
    row = _row(world, "d-q")
    assert row.consumed_offset == absorb_at and row.updated_at == world.clock_ms + 5_000


def test_updated_at_only_moves_forward_on_a_plain_cas(tmp_path: Path) -> None:
    """E2: even a CAS that wins never turns ``updated_at`` back to an older clock."""
    world, absorb_at = _queued_world(tmp_path)
    with Store(world.db) as store:
        assert store.update_delivery("d-q", "accepted", updated_at=world.clock_ms + 9_000)
        assert store.update_delivery(
            "d-q", "accepted", consumed_offset=absorb_at, updated_at=world.clock_ms
        )
    assert _row(world, "d-q").updated_at == world.clock_ms + 9_000


def test_planning_runs_while_a_peer_holds_the_write_lock(tmp_path: Path) -> None:
    """E2: transcript I/O and the snapshot read take no write lock; the commit waits for
    the peer's lock (busy timeout), fails cleanly while it is held, lands after."""
    world, absorb_at = _queued_world(tmp_path)
    live = _live(world)
    with Store(world.db) as holder, Store(world.db) as store:
        holder.conn.execute("BEGIN IMMEDIATE")
        plan = bridge_delivery.plan_session(store, SID, world.clock_ms, live)
        assert plan is not None and len(plan.writes) == 1
        store.conn.execute("PRAGMA busy_timeout=50")
        with pytest.raises(sqlite3.OperationalError):
            bridge_delivery.commit_plan(store, plan)
        assert not store.conn.in_transaction
        holder.conn.rollback()
        assert bridge_delivery.commit_plan(store, plan)
    assert _row(world, "d-q").consumed_offset == absorb_at


def test_failed_event_insert_rolls_the_row_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2: a terminal row change and its event land together or not at all."""
    world, _absorb_at = _queued_world(tmp_path)
    world.write(ask("toolu_q", [question("Which?", ["a", "b"])]))
    with Store(world.db) as store:
        plan = bridge_delivery.plan_session(store, SID, world.clock_ms, _live(world))
        assert plan is not None and plan.changes == [("d-q", "needs_input")]

        def _boom(*_args: Any) -> int | None:
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(store, "_insert_event", _boom)
        with pytest.raises(sqlite3.OperationalError):
            bridge_delivery.commit_plan(store, plan)
        assert not store.conn.in_transaction
    row = _row(world, "d-q")
    assert row.state == "accepted" and row.consumed_offset == -1
    assert _events(world) == []


def test_commit_refuses_inside_an_outer_transaction(tmp_path: Path) -> None:
    """E2: the validated commit never ends a transaction its caller opened."""
    world, _absorb_at = _queued_world(tmp_path)
    with Store(world.db) as store:
        plan = bridge_delivery.plan_session(store, SID, world.clock_ms, _live(world))
        assert plan is not None
        store.conn.execute("BEGIN")
        with pytest.raises(RuntimeError):
            bridge_delivery.commit_plan(store, plan)
        assert store.conn.in_transaction
        store.conn.rollback()
