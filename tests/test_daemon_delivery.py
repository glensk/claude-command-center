"""The daemon's delivery sweep (tp#3135 B11): every pass advances open deliveries itself.

Each test runs the real ``daemon.run_once`` against a fake machine (``bridgestub.World``):
the sweep only calls the delivery engine, so these pin WHERE it runs (first, isolated,
not on dry-run) and that a client reading ``ccc events`` sees what the daemon wrote once.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from bridgestub import SID, World, ask, dequeue, enqueue, question, queued, run_cli, turn_end, user

from command_center import bridge_delivery, bridge_target, config, daemon, input_ledger
from command_center.bridge_store import Delivery
from command_center.store import Store

SID2 = "00000002-0000-4000-8000-000000000002"
HOUR_MS = 3600 * 1000


def _bind(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the daemon's store and the bridge seams at *world*; no pruning of its row."""
    real_load = config.load_config

    def _load() -> config.Config:
        cfg = real_load()
        cfg.prune_headless = False
        cfg.sync_tab_titles = False
        return cfg

    monkeypatch.setattr(config, "load_config", _load)
    monkeypatch.setattr(daemon, "Store", lambda: Store(world.db))
    monkeypatch.setattr(bridge_target, "default_deps", world.deps)


def _pass(dry_run: bool = False) -> daemon.DaemonReport:
    return daemon.run_once(
        dry_run=dry_run, do_reap=False, do_summary=False, do_progress=False, do_alerts=False
    )


def _send(world: World, mp: pytest.MonkeyPatch, cap: pytest.CaptureFixture[str], text: str) -> str:
    _code, env, _err = run_cli(mp, cap, world, ["send", "-s", SID, "-j"], stdin=text)
    assert env is not None and env["data"] is not None, env
    return str(env["data"]["delivery_id"])


def _row(world: World, did: str) -> Delivery:
    with Store(world.db) as store:
        d = store.get_delivery(did)
    assert d is not None
    return d


def _size(world: World) -> int:
    return world.transcript.stat().st_size


@pytest.fixture(name="busy")
def busy_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(tmp_path, status="busy")
    world.write(user("long running job"))
    world.on_text = lambda w, text: w.write(enqueue(text))
    _bind(world, monkeypatch)
    return world


def test_only_its_own_absorber_consumes_and_the_next_turn_end_completes(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R-b: the sweep never consumes on a bare dequeue, a remove, another prompt's absorber
    or a turn end; its own absorber sets the exact offset; the next turn end completes."""
    did = _send(busy, monkeypatch, capsys, "voice prompt")
    assert _row(busy, did).state == "accepted"
    busy.write(
        dequeue(),
        {"type": "queue-operation", "operation": "remove"},
        queued("an unrelated prompt"),
        *turn_end("the long job is done"),
    )
    assert not _pass().deliveries  # session live, clock unexpired: nothing to move
    row = _row(busy, did)
    assert (row.state, row.consumed_offset) == ("accepted", -1)

    absorber = _size(busy)
    busy.write(queued("voice prompt"))  # absorbed mid-turn; the turn is still running
    _pass()
    row = _row(busy, did)
    assert (row.state, row.consumed_offset, row.terminal_at) == ("accepted", absorber, 0)

    busy.write(*turn_end("voice prompt done"))
    report = _pass()
    row = _row(busy, did)
    assert row.state == "completed" and row.terminal_at == busy.clock_ms
    assert report.deliveries == [f"{did[:8]}:completed"]
    assert f"delivery {did} -> completed at={busy.clock_ms}" in capsys.readouterr().out
    with Store(busy.db) as store:
        assert store.events_after(0) == []  # a success is silent


def test_dry_run_skips_the_sweep(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    did = _send(busy, monkeypatch, capsys, "voice prompt")
    busy.write(queued("voice prompt"), *turn_end())
    assert not _pass(dry_run=True).deliveries
    assert _row(busy, did).state == "accepted"
    _pass()
    assert _row(busy, did).state == "completed"


def test_a_failing_candidate_still_lets_another_delivery_and_the_input_pass_advance(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    did = _send(busy, monkeypatch, capsys, "voice prompt")
    input_id = input_ledger.record(
        busy.store,
        session_id=SID,
        kind="send",
        origin="caller",
        text="typed by a tool",
        config_dir=str(busy.config_dir),
        cwd="/repo",
        transcript=busy.transcript,
        paste=False,
        now_ms=busy.clock_ms,
        gaps=busy.tmp / "gaps.jsonl",
    )
    assert input_id is not None
    busy.write(queued("voice prompt"), *turn_end(), user("typed by a tool"))

    real_advance = bridge_delivery.advance_session
    seen: list[str] = []

    def _advance(store: Store, session_id: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(session_id)
        if session_id == SID2:
            raise sqlite3.OperationalError("database is locked")
        return real_advance(store, session_id, *args, **kwargs)

    monkeypatch.setattr(bridge_delivery, "advance_session", _advance)
    monkeypatch.setattr(Store, "open_delivery_sessions", lambda _self: [SID2, SID])
    report = _pass()
    assert seen == [SID2, SID]  # the failing candidate came first
    assert _row(busy, did).state == "completed"
    assert report.deliveries == [f"{did[:8]}:completed"]
    assert input_id[:8] in report.inputs_matched  # the delivery's own ledger row too
    assert f"delivery sweep {SID2[:8]}: OperationalError" in capsys.readouterr().err


@pytest.mark.usefixtures("busy")
def test_a_failing_candidate_query_still_lets_the_input_pass_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _broken(_self: Store) -> list[str]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "open_delivery_sessions", _broken)
    ran: list[str] = []

    def _pending(_self: Store) -> list[str]:
        ran.append("inputs")
        return []

    monkeypatch.setattr(Store, "pending_input_sessions", _pending)
    report = _pass()
    assert not report.deliveries and ran == ["inputs"]
    assert "delivery sweep failed: OperationalError" in capsys.readouterr().err


def test_the_sweep_runs_before_reconcile(
    busy: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A raising ``reconcile`` (the pass's first fallible step) cannot starve the sweep."""
    did = _send(busy, monkeypatch, capsys, "voice prompt")
    busy.write(queued("voice prompt"), *turn_end())

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(daemon, "reconcile_pass", _boom)
    with pytest.raises(RuntimeError):
        _pass()
    assert _row(busy, did).state == "completed"


@pytest.mark.parametrize(
    ("kind", "state"), [("needs_input", "needs_input"), ("delivery_failed", "timed_out")]
)
def test_a_daemon_written_problem_event_is_read_once_by_an_events_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    state: str,
) -> None:
    world = World(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    _bind(world, monkeypatch)
    did = _send(world, monkeypatch, capsys, "set it up")
    if state == "needs_input":
        world.write(ask("toolu_q", [question("Which?", ["a", "b"])]))
    else:
        world.clock_ms += 7 * HOUR_MS  # no turn end within 6 h
    _pass()

    # Before any `ccc events` call: the daemon alone wrote the row and its event.
    assert _row(world, did).state == state
    with Store(world.db) as store:
        (event,) = store.events_after(0)
    assert (event.kind, event.detail_obj()["delivery_id"]) == (kind, did)

    _pass()  # a second pass writes nothing more
    _code, env, _err = run_cli(monkeypatch, capsys, world, ["events", "-j"])
    assert env is not None
    first = env["data"]
    assert [(e["kind"], e["detail"]["delivery_id"]) for e in first["events"]] == [(kind, did)]
    _code, env, _err = run_cli(
        monkeypatch, capsys, world, ["events", "-a", str(first["next_cursor"]), "-j"]
    )
    assert env is not None
    assert env["data"]["events"] == []
    assert env["data"]["next_cursor"] == first["next_cursor"]
