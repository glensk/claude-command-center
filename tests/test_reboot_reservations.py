"""tp#3247 B5i: the reboot reservation client — confirmation rules, the per-source lock the
tp child inherits, the bounded call and the release outcomes (``tests/tpfake.py`` plays tp)."""

from __future__ import annotations

import json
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


def _reserve(res: rr.Reservations, transfer: str = "t1", target: str = TGT, **more: Any) -> Any:
    return res.reserve(
        transfer=transfer, source=SRC, target=target, generation="g1", role="clean", **more
    )


def _without(tp: FakeTp, what: str) -> rr.Reservations:
    """*tp* with one answer that does not fit: what ccc must not take for a proof."""

    def run(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        if what == "still held" and argv[0] == "handoff":
            tp.calls.append(argv)  # exit 0, nothing moved
            return 0, '{"ok": true, "changed": false, "results": []}', ""
        code, out, err = tp.run(argv, timeout, lock_fd)
        doc = json.loads(out)
        if what == "old reply" and argv[0] == "handoff":
            doc = {"ok": True, "dry_run": False, "reservation": {"kind": "reboot"}}
        elif what == "one refused" and argv[0] == "handoff":
            doc["results"][0]["ok"] = False
        elif what == "partial" and argv[0] == "held" and "," in argv[2]:
            doc["items"][1]["items"].pop()
        elif what == "one session" and argv[0] == "held" and "," in argv[2]:
            doc["items"].pop()
        elif what == "other transfer" and argv[0] == "log":
            doc["items"][0]["diff"]["transfer"] = "t2"
        elif what == "other source" and argv[0] == "log":
            doc["items"][0]["diff"]["holder"][0] = "someone-else"
        elif what == "no log" and argv[0] == "log":
            doc = {"items": [{}]}
        return code, json.dumps(doc), err

    return rr.Reservations(runner=run, now=lambda: NOW)


@pytest.mark.parametrize(
    ("what", "problem"),
    [
        ("still held", "the source still holds tp#1, tp#2"),
        ("old reply", "does not say which tickets moved"),
        ("one refused", "was not moved"),
        ("partial", "tp#2 did not go to the successor"),
        ("one session", "unreadable reply of tp held"),
        ("other transfer", "tp#1, tp#2 did not go to the successor"),
        ("other source", "tp#1, tp#2 did not go to the successor"),
        ("no log", "unreadable reply of tp log"),
    ],
)
def test_a_reserve_counts_only_when_the_state_proves_it(what: str, problem: str) -> None:
    tp = FakeTp(now=lambda: NOW)
    for _ in range(2):
        tp.give(SRC)
    res = _without(tp, what)
    got = _reserve(res)
    assert not got.ok and problem in got.error and res.confirmed("t1") is None


def test_a_repeated_reserve_proves_the_first_one_again() -> None:
    """tp answers a repeated call with an empty list: the same as for a source without
    tickets, so the tickets and the time come from tp's log."""
    clock = [NOW]
    tp = FakeTp(now=lambda: clock[0], lose_reply=1)
    res = tp.reservations()
    assert "timed out" in _reserve(res).error
    clock[0] += timedelta(hours=1)
    got = _reserve(res)
    intent = res.get("t1")
    assert got.ok and got.at == NOW.isoformat() and intent is not None and intent.tickets == "1"
    assert got.expires == (NOW + timedelta(hours=rr.SPARE_HOURS)).isoformat()


@pytest.mark.parametrize(
    ("verb", "holder", "fits"), [("tick", "", False), ("release", "", True), ("claim", "x", True)]
)
def test_a_ticket_gone_since_counts_as_lost_unless_a_command_took_it(
    verb: str, holder: str, fits: bool
) -> None:
    tp = FakeTp(now=lambda: NOW)
    res = tp.reservations()
    assert _reserve(res).ok
    tp.change("1", verb, holder)
    assert _reserve(res).ok is fits


def test_after_its_cap_only_recovery_goes_on_without_the_lost_tickets() -> None:
    clock = [NOW]
    tp = FakeTp(now=lambda: clock[0])
    res = tp.reservations()
    assert _reserve(res).ok
    clock[0] += timedelta(hours=rr.SPARE_HOURS)
    assert "expired" in _reserve(res, late=True).error  # tp has not ended the claim yet
    tp.change("1", "tick", "")
    assert not _reserve(res).ok
    got = _reserve(res, late=True)
    assert got.ok and got.error == "given up by tp before: tp#1"


def test_a_second_transfer_waits_until_the_first_gave_its_tickets_back() -> None:
    tp = FakeTp(now=lambda: NOW)
    res = tp.reservations()
    assert _reserve(res).ok
    got = _reserve(res, "t2", "other-target")
    assert not got.ok and got.error == "transfer t1 still keeps tp#1"
    assert res.enqueue_terminal("t1", "failed") == "pending"
    tp.fail = 1
    assert not _reserve(res, "t2", "other-target").ok and tp.tickets == {"1": TGT}
    assert _reserve(res, "t2", "other-target").ok and tp.tickets == {"1": "other-target"}


@pytest.mark.parametrize("what", ["still held", "old reply", "one refused"])
def test_an_unproven_release_stays_pending(what: str) -> None:
    tp = FakeTp(now=lambda: NOW)
    assert _reserve(tp.reservations()).ok
    res = _without(tp, what)
    assert res.enqueue_terminal("t1", "failed") == "pending"
    got = res.release("t1")
    intent = res.get("t1")
    assert not got.ok and intent is not None and intent.release_state == "pending"


def test_a_release_whose_reply_was_lost_is_proven_by_the_retry() -> None:
    tp = FakeTp(now=lambda: NOW)
    res = tp.reservations()
    assert _reserve(res).ok and res.enqueue_terminal("t1", "failed") == "pending"
    tp.lose_reply = 1
    assert not res.release("t1").ok
    assert res.release("t1").state == "released" and tp.tickets == {"1": SRC}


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
    assert tp.reserves() == []
    assert not tp.slots
    intent = res.get("t1")
    assert intent is not None and intent.release_state == "none"
    assert intent.state != "reserved" and res.confirmed("t1") is None
