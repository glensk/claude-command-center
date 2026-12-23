"""tp#3247 B5i: the reboot reservation client — confirmation rules, the per-source lock the
tp child inherits, the bounded call and the release outcomes (``tests/tpfake.py`` plays tp)."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tpfake import FakeTp

from command_center import reboot_reservations as rr
from command_center.store import Store

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
SRC = "11111111-0000-4000-8000-00000000000a"
TGT = "22222222-0000-4000-8000-00000000000a"


def _reply(**over: Any) -> dict[str, Any]:
    res = {
        "kind": "reboot",
        "from": SRC,
        "to": TGT,
        "at": NOW.isoformat(),
        "expires": (NOW + timedelta(days=7)).isoformat(),
        "transfer": "t1",
        "generation": "g1",
    }
    res.update(over)
    return {"ok": True, "dry_run": False, "reservation": res}


@pytest.mark.parametrize(
    ("doc", "problem"),
    [
        (_reply(), ""),
        (None, "no JSON reply"),
        ({"ok": False}, "reply without a reservation"),
        (_reply(kind="offer"), "reply kind"),
        (_reply(to="someone-else"), "reply to"),
        (_reply(transfer="t2"), "reply transfer"),
        (_reply(generation="g0"), "reply generation"),
        (_reply(expires="soon"), "readable expiry"),
        (_reply(expires=(NOW - timedelta(seconds=1)).isoformat()), "expired"),
    ],
)
def test_confirmation_needs_every_field_and_a_future_expiry(
    doc: dict[str, Any] | None, problem: str
) -> None:
    got = rr.confirm_problem(doc, source=SRC, target=TGT, transfer="t1", generation="g1", now=NOW)
    assert (got == "") if not problem else (problem in got)


def test_lock_is_held_until_the_tp_child_exits() -> None:
    with rr.source_lock(SRC, 1.0) as fd:
        child = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            pass_fds=(fd,),
        )
    try:  # the parent let go (an interrupted ccc): the child still holds the lock
        with pytest.raises(TimeoutError), rr.source_lock(SRC, 0.3):
            pass
    finally:
        child.communicate(b"")
    with rr.source_lock(SRC, 1.0):
        pass  # free once the child exited


def test_no_budget_left_means_no_tp_call() -> None:
    tp = FakeTp(now=lambda: NOW)
    got = tp.reservations().reserve(
        transfer="t1", source=SRC, target=TGT, generation="g1", role="clean", budget=0.5
    )
    assert not got.ok and got.error == "no time left in the budget" and not tp.calls


def test_missing_tp_and_bad_json_leave_it_unconfirmed() -> None:
    tp = FakeTp(now=lambda: NOW, down=True)
    res = tp.reservations()
    got = res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean")
    assert got.state == "reserve_error" and "tp not found" in got.error
    assert res.confirmed("t1") is None

    def garbage(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        del argv, timeout, lock_fd
        return 0, "not json", ""

    res = rr.Reservations(runner=garbage, now=lambda: NOW)
    got = res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean")
    intent = res.get("t1")
    assert got.error == "no JSON reply" and intent is not None and intent.state == "reserve_error"


def test_without_a_tp_database_nothing_needs_protection_or_release() -> None:
    """The row protects like a reservation, for a bounded time, and its release completes."""
    clock = [NOW]
    tp = FakeTp(now=lambda: clock[0], absent=True)
    res = tp.reservations()
    got = res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean")
    assert got.ok and got.state == "no_database" and res.confirmed("t1") is not None
    clock[0] = NOW + timedelta(days=rr.NO_DATABASE_DAYS)
    assert res.confirmed("t1") is None
    assert res.enqueue_terminal("t1", "") == "pending" and res.release("t1").state == "none"


def test_confirmed_reserve_is_never_downgraded_by_a_later_error() -> None:
    tp = FakeTp(now=lambda: NOW)
    res = tp.reservations()
    assert res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean").ok
    tp.down = True
    res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean")
    assert res.confirmed("t1") is not None


def test_reserve_rechecks_the_release_under_the_source_lock() -> None:
    """tp#3247 B6c: a reserve paused after its intent read, overtaken by the terminal
    release (answered ``none``), never publishes a reservation afterwards."""
    tp = FakeTp(now=lambda: NOW)
    opened: list[int] = []

    class PausedStore(Store):
        def __exit__(self, *exc: object) -> None:
            super().__exit__(*exc)
            opened.append(1)
            if len(opened) == 1:  # the reserve's first intent read is done, no lock yet
                other = tp.reservations()
                assert other.enqueue_terminal("t1", "") == "pending"
                assert other.release("t1").state == "none"

    res = rr.Reservations(runner=tp.run, now=lambda: NOW, store=PausedStore)
    got = res.reserve(transfer="t1", source=SRC, target=TGT, generation="g1", role="clean")
    assert got.state == "skipped" and not got.ok and got.error == "release none"
    assert [argv for argv in tp.calls if "-x" not in argv] == []
    assert not tp.slots
    intent = res.get("t1")
    assert intent is not None and intent.release_state == "none"
    assert intent.state != "reserved" and res.confirmed("t1") is None
