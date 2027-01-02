"""The display change stamp: each write site bumps its scope once per publication.

``changestamp``'s module docstring lists the write sites of what ``slapi`` renders
(``cccrows`` and ``aimbar``); here each bumping site is driven once and must raise exactly
its scope's counter by one, a display-neutral site and a beat-only run must leave every
counter alone, concurrent writers must never lose a bump, and a failing bump must leave
the publication intact.
"""

from __future__ import annotations

# pylint: disable=redefined-outer-name,unused-import  # pytest fixtures (``seats``)
import gc
import os
import sqlite3
import stat
import threading
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_slapi import NOW, SID_W, Seats, _payload, seats  # noqa: F401

from command_center import changestamp, config, entrypoint, seatfull, slapi
from command_center.store import Store

SID = "sess-stamp"
OTHER = "sess-other"


def _counters(directory: Path) -> dict[str, int]:
    return {scope: counter for scope, (counter, _ns) in changestamp.read(directory).items()}


def _delta(directory: Path, action: Callable[[], object]) -> dict[str, int]:
    """The counters *action* raised, scope by scope (unchanged scopes left out)."""
    before = _counters(directory)
    action()
    after = _counters(directory)
    return {s: n - before.get(s, 0) for s, n in after.items() if n != before.get(s, 0)}


@pytest.fixture()
def store() -> Iterator[Store]:
    built = Store(config.db_path())
    built.ensure(SID, cwd="/repo/stamp")
    built.ensure(OTHER, cwd="/repo/stamp")
    yield built
    built.close()


def _stamps() -> Path:
    return changestamp.stamp_dir(config.app_home())


def test_columns_cover_the_status_line_and_the_aim_bar() -> None:
    """Every ``sessions`` column ``ccc statusline`` and ``ccc aim`` read is a sid column."""
    assert set(entrypoint.STATUSLINE_COLUMNS) <= set(changestamp.SID_COLUMNS)
    assert {"aim", "manual_progress", "aim_met", "deadline", "blocked_on"} <= set(
        changestamp.SID_COLUMNS
    )


def _site(store: Store, action: Callable[[], object]) -> dict[str, int]:
    """The counters *action* raised; each must equal the publications (commits) noting it."""
    conn = store.conn
    assert isinstance(conn, changestamp.StampConnection)
    published: list[frozenset[str]] = []
    original = conn.stamp_publish

    def recording() -> int:
        if conn.stamp_pending:
            published.append(frozenset(conn.stamp_pending))
        return original()

    conn.stamp_publish = recording  # type: ignore[method-assign]
    try:
        got = _delta(_stamps(), action)
    finally:
        del conn.stamp_publish
    assert published, "the site published nothing"
    for scope, count in got.items():
        assert count == sum(scope in scopes for scopes in published), (scope, published)
    assert set(got) == set().union(*published)
    return got


def test_store_sites_bump_their_scope_once_per_publication(store: Store) -> None:
    """Each displayed write bumps its scope, exactly once per commit that changed it."""
    sid = f"sid-{SID}"
    assert set(_site(store, lambda: store.ensure("sess-new", cwd="/x"))) == {"sid-sess-new"}
    assert _site(store, lambda: store.set_aim(SID, "ship the stamp")) == {sid: 1}
    assert set(_site(store, lambda: store.set_subgoals(SID, ["one", "two"]))) == {sid}
    first = store.list_subgoals(SID)[0].id
    assert _site(store, lambda: store.set_subgoal_checked(first, True)) == {sid: 1}
    assert _site(store, lambda: store.update_fields(SID, status="busy")) == {sid: 1}
    assert _site(store, lambda: store.update_fields(SID, next_step="n")) == {sid: 1}
    assert _site(store, lambda: store.update_fields(SID, handed_off_to=OTHER)) == {sid: 1}
    assert set(_site(store, lambda: store.set_short_aim(SID, "stamp"))) == {sid}
    assert _site(store, lambda: store.mark_done(SID, close=True)) == {sid: 1}
    assert _site(store, lambda: store.mark_not_done(SID)) == {sid: 1}
    draft = "sess-draft"
    got = _site(store, lambda: store.create_draft(draft, "/x", "later", fire_at=NOW + 600))
    assert set(got) == {f"sid-{draft}", "all"}
    assert _site(store, lambda: store.update_fields(draft, fire_at=0)) == {
        f"sid-{draft}": 1,
        "all": 1,
    }
    assert set(_site(store, lambda: store.delete("sess-new"))) == {"sid-sess-new"}


def test_one_bump_per_publication(store: Store) -> None:
    """Several writes in one transaction bump once; a ``with conn:`` commit too; a rollback
    bumps nothing."""
    directory = _stamps()
    sid = f"sid-{SID}"

    def several() -> None:
        store.conn.execute("BEGIN IMMEDIATE")
        store.conn.execute("UPDATE sessions SET aim = 'a1' WHERE session_id = ?", (SID,))
        store.conn.execute("UPDATE sessions SET next_step = 's1' WHERE session_id = ?", (SID,))
        store.conn.execute("UPDATE sessions SET todos = 't1' WHERE session_id = ?", (SID,))
        store.conn.commit()

    assert _delta(directory, several) == {sid: 1}

    def context() -> None:
        with store.conn:
            store.conn.execute("UPDATE sessions SET aim = 'a2' WHERE session_id = ?", (SID,))
            store.conn.execute("UPDATE sessions SET aim = 'a3' WHERE session_id = ?", (OTHER,))

    assert _delta(directory, context) == {sid: 1, f"sid-{OTHER}": 1}

    def rolled_back() -> None:
        store.conn.execute("UPDATE sessions SET aim = 'gone' WHERE session_id = ?", (SID,))
        store.conn.rollback()

    assert not _delta(directory, rolled_back)
    assert not _delta(directory, store.conn.commit)  # nothing noted, nothing bumped


def test_display_neutral_sites_do_not_bump(store: Store) -> None:
    """Columns and tables outside the read set, and a write of the same value, never bump."""
    directory = _stamps()
    store.update_fields(SID, status="busy", aim="kept")

    def names() -> None:
        store.conn.execute(
            "UPDATE sessions SET canonical_name = 'n', thread_id = 't' WHERE session_id = ?",
            (SID,),
        )
        store.conn.commit()

    for action in (
        lambda: store.update_fields(SID, effort="high"),
        lambda: store.update_fields(SID, status="busy", aim="kept"),  # unchanged values
        lambda: store.acquire_file_lock(SID, "/x/file.py", NOW, {SID}, 60_000),
        lambda: store.bump_subagents(SID, 1),
        lambda: store.arm_close(SID, NOW),
        names,
    ):
        assert not _delta(directory, action)


def test_effects_seat_and_role_mark(seats: Seats) -> None:  # noqa: F811
    """A capture bumps a seat only when its row changes and the role mark when it changes;
    a beat-only rerun bumps nothing."""
    caller = seats.caller(str(seats.work))
    directory = slapi.change_stamp_dir(caller)
    sid = f"sid-{SID_W}"
    first = _delta(directory, lambda: slapi.run_effects(caller, _payload(SID_W, 50.0), NOW))
    assert first[sid] == 1  # the adopted session's mark file was written
    assert set(first) <= {sid, "seat-private", "seat-work"}  # first rows ever: stamped
    again = NOW + 61  # past the beat's 60 s throttle: this run writes the beat
    assert not _delta(directory, lambda: slapi.run_effects(caller, _payload(SID_W, 50.0), again))
    assert not _delta(directory, lambda: slapi.run_effects(caller, _payload(SID_W, 51.0), again))
    full = _delta(directory, lambda: slapi.run_effects(caller, _payload(SID_W, 99.0), again))
    assert full == {"seat-work": 1}
    assert not _delta(directory, lambda: slapi.run_effects(caller, _payload(SID_W, 99.0), again))
    os.unlink(seats.tmp / "tp-cache" / "session-role" / SID_W)
    assert _delta(directory, lambda: slapi.run_effects(caller, None, again, session_id=SID_W)) == {
        sid: 1
    }


def test_seat_rows_follow_the_row_text(tmp_path: Path) -> None:
    """``seatfull.stamp_rows`` digests each account's row: same doc, no bump."""
    doc: dict[str, Any] = {
        "version": 1,
        "threshold_pct": 98.0,
        "accounts": {
            "private": {"full": True, "pct": 99.0, "room": False, "window": "seven_day"},
            "work": {"full": False, "pct": 10.0, "room": True, "window": "seven_day"},
        },
    }
    directory = changestamp.stamp_dir(tmp_path)
    assert _delta(directory, lambda: seatfull.stamp_rows(tmp_path, doc)) == {
        "seat-private": 1,
        "seat-work": 1,
    }
    assert not _delta(directory, lambda: seatfull.stamp_rows(tmp_path, doc))
    doc["accounts"]["work"]["pct"] = 20.0  # private's row names work's figure
    assert _delta(directory, lambda: seatfull.stamp_rows(tmp_path, doc)) == {"seat-private": 1}


def test_config_save_bumps_all_on_change() -> None:
    directory = _stamps()
    cfg = config.load_config()
    cfg.aim_score_threshold = 61
    assert _delta(directory, lambda: config.save_config(cfg)) == {"all": 1}
    assert not _delta(directory, lambda: config.save_config(config.load_config()))


def test_statusline_beat_alone_does_not_bump(seats: Seats) -> None:  # noqa: F811
    directory = changestamp.stamp_dir(seats.app_home)
    assert not _delta(
        directory,
        lambda: entrypoint._statusline_beat(
            str(seats.app_home), str(seats.shared), SID_W, (NOW + 3600) * 1000
        ),
    )


def test_concurrent_writers_never_lose_a_bump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Threads with their own lock descriptors and two Store connections: every bump lands.

    The lock wait is raised so a loaded machine cannot turn this into the give-up path
    (``test_failing_bump_leaves_the_publication_intact`` covers that one).
    """
    monkeypatch.setattr(changestamp, "LOCK_WAIT_SEC", 60.0)
    directory = tmp_path / changestamp.DIR_NAME
    rounds, workers = 40, 4

    def bumper() -> None:
        for _ in range(rounds):
            assert changestamp.bump(directory, ["all"]) == 1

    threads = [threading.Thread(target=bumper) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _counters(directory) == {"all": rounds * workers}

    db = tmp_path / "state.db"
    with Store(db) as first:
        first.ensure(SID, cwd="/x")  # Store.ensure is not race-safe: one insert, up front

    def writer(name: str) -> None:
        with Store(db, check_same_thread=False) as own:
            for i in range(rounds):
                own.update_fields(SID, next_step=f"{name}-{i}")

    writers = [threading.Thread(target=writer, args=(f"w{n}",)) for n in range(2)]
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join()
    # One insert plus one bump per update commit: the two writers' values always differ,
    # so every update commit changed the column.
    assert _counters(directory)[f"sid-{SID}"] == 1 + 2 * rounds


def test_missing_directory_is_created_private(tmp_path: Path) -> None:
    directory = tmp_path / "home" / changestamp.DIR_NAME
    assert changestamp.bump(directory, ["all", "sid-x"]) == 2
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    counter, ns, digest = changestamp.parse((directory / "all").read_text(encoding="utf-8"))
    assert (counter, digest) == (1, "")
    assert ns > 0
    assert not [n for n in os.listdir(directory) if n.endswith(".tmp")]


def test_failing_bump_leaves_the_publication_intact(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stamp directory that cannot be created: the commit stands, the failure is logged."""
    monkeypatch.setattr(changestamp, "_LAST_LOG", [0.0])
    directory = _stamps()
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists():
        for name in os.listdir(directory):
            os.unlink(directory / name)
        directory.rmdir()
    directory.write_text("not a directory\n", encoding="utf-8")
    store.update_fields(SID, aim="still published")
    check = sqlite3.connect(config.db_path())
    try:
        (aim,) = check.execute("SELECT aim FROM sessions WHERE session_id = ?", (SID,)).fetchone()
    finally:
        check.close()
    assert aim == "still published"
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert "\tchange-stamp\tbump sid-sess-stamp failed" in log


def test_install_needs_the_stamp_connection(tmp_path: Path) -> None:
    plain = sqlite3.connect(tmp_path / "plain.db")
    try:
        assert changestamp.install(plain, tmp_path / changestamp.DIR_NAME) is False
    finally:
        plain.close()
    with Store(tmp_path / "state.db") as built:
        assert isinstance(built.conn, changestamp.StampConnection)
        assert built.conn.stamp_dir == tmp_path / changestamp.DIR_NAME


def test_dropped_store_releases_its_connection(tmp_path: Path) -> None:
    """The installed SQL function must not keep the connection alive: a Store dropped
    without ``close()`` frees its connection (and its file descriptors) like a plain one."""
    built = Store(tmp_path / "state.db")
    built.ensure(SID, cwd="/repo/stamp")
    conn_ref = weakref.ref(built.conn)
    del built
    gc.collect()
    assert conn_ref() is None


def test_slapi_exposes_the_directory_and_scopes(seats: Seats) -> None:  # noqa: F811
    caller = seats.caller(str(seats.work))
    assert slapi.change_stamp_dir(caller) == seats.app_home / changestamp.DIR_NAME
    assert slapi.change_stamp_scopes(caller, SID_W) == ("all", f"sid-{SID_W}", "seat-work")
    assert (slapi.CHANGE_STAMP_ALL, slapi.CHANGE_STAMP_SID_PREFIX) == (
        changestamp.SCOPE_ALL,
        changestamp.SID_PREFIX,
    )
    assert slapi.CHANGE_STAMP_SEAT_PREFIX == changestamp.SEAT_PREFIX
    slapi.run_effects(caller, _payload(SID_W, 50.0), NOW)
    assert f"sid-{SID_W}" in slapi.change_stamps(caller)
