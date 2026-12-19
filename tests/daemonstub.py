"""The faked transfer world shared by the ``test_daemon_handoff*.py`` modules.

Its ``spawns`` and ``ps`` fixtures reach the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from command_center import (
    continue_session,
    daemon,
    handoff_sweep,
    spawn,
    terminal,
)
from command_center.daemon import DaemonReport, _run_handoff_finalize
from command_center.models import LiveSession
from command_center.store import Store
from command_center.transfer_store import ACCEPTED, OPENED, Transfer

SRC = "aaaaaaaa-1111-2222-3333-444444444444"


DST = "bbbbbbbb-1111-2222-3333-444444444444"


SRC2 = "cccccccc-1111-2222-3333-444444444444"


DST2 = "dddddddd-1111-2222-3333-444444444444"


WINDOW = handoff_sweep.PACING_MS


class _Spawns:
    """The stubbed ``spawn_ccc``: records each closer, returns ``ok``."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.ok = True

    def __call__(self, args: list[str], *, internal: bool = True) -> bool:
        del internal
        self.calls.append(args)
        return self.ok


@pytest.fixture(name="spawns")
def _spawns(monkeypatch: pytest.MonkeyPatch) -> _Spawns:
    stub = _Spawns()
    monkeypatch.setattr(spawn, "spawn_ccc", stub)

    def no_kill(*_a: object) -> None:
        raise AssertionError("the handoff sweep must never signal a process")

    monkeypatch.setattr(daemon.os, "kill", no_kill)
    return stub


def _closer(tid: str, sid: str = SRC) -> list[str]:
    return ["close-now", "--handoff-transfer", tid, "--session", sid]


def _live(sid: str = SRC, status: str = "idle") -> dict[str, LiveSession]:
    return {sid: LiveSession(4242, sid, "/repo", raw_status=status, alive=True)}


def _transfer(state: str, *, src: str = SRC, dst: str = DST, capped: bool = False) -> str:
    """A transfer of *src* → *dst* driven to *state* (``accepted`` or ``finalized``)."""
    tid = "t" + src[:6] + dst[:6]
    with Store() as store:
        store.ensure(src, "/repo")
        store.ensure(dst, "/repo")
        store.create_transfer(
            Transfer(transfer_id=tid, source_session=src, target_session=dst, capped=capped), 1
        )
        assert store.transition_transfer(tid, OPENED, 2)
        assert store.transition_transfer(tid, ACCEPTED, 3)
        if state == "finalized":
            transfer = store.get_transfer(tid)
            assert continue_session.finalize(store, transfer, arm_close=not capped)
    return tid


def _state(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.state


def _row(sid: str = SRC) -> Any:
    with Store() as store:
        row = store.get(sid)
    assert row is not None
    return row


def _sweep(
    snapshot: dict[str, LiveSession] | None = None, *, dry_run: bool = False
) -> DaemonReport:
    report = DaemonReport()
    with Store() as store:
        _run_handoff_finalize(store, _live() if snapshot is None else snapshot, report, dry_run)
    return report


def _events() -> str:
    from command_center import config

    path = config.app_home() / "events.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _set_row(sid: str, **fields: Any) -> None:
    sets = ", ".join(f"{name} = ?" for name in fields)
    with Store() as store:
        store.conn.execute(
            f"UPDATE sessions SET {sets} WHERE session_id = ?",  # noqa: S608 - test names
            (*fields.values(), sid),
        )
        store.conn.commit()


class _Ps:
    """The stubbed ``ps``: a table (``{}`` = unreadable) and per-pid identities."""

    def __init__(self) -> None:
        self.table: dict[int, Any] = {1: object()}
        self.idents: dict[int, terminal.Identity] = {}
        self.reads = 0

    def ps_table(self) -> dict[int, Any]:
        self.reads += 1
        return self.table

    def probe(self, pid: int, table: dict[int, Any] | None = None) -> terminal.Identity:
        assert table == self.table, "the sweep probes against its one shared ps table"
        if not table:
            return terminal.Identity(terminal.IDENTITY_PS_UNREADABLE)
        return self.idents.get(pid, terminal.Identity(terminal.IDENTITY_PID_GONE))


@pytest.fixture(name="ps")
def _ps(monkeypatch: pytest.MonkeyPatch) -> _Ps:
    stub = _Ps()
    monkeypatch.setattr(terminal, "ps_table", stub.ps_table)
    monkeypatch.setattr(terminal, "probe_identity", stub.probe)
    return stub
