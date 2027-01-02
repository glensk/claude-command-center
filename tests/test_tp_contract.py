"""The installed ``tp`` answers ccc's calls around a restart the way ccc reads them.

It runs on an empty store of its own: the tables are copied from the store of this user (only
its schema is read, never a row of it), under a new ``HOME``. Skipped only where tp or its
store is missing."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from command_center import reboot_headless as rh
from command_center import reboot_reservations as res_mod
from command_center import reboot_resume as rr
from command_center import update_window as uw

SRC = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
REAL_STORE = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/share/tp/tp.sqlite3"

Tp = Callable[..., Any]


def _copy_schema(to: Path) -> None:
    with closing(sqlite3.connect(f"file:{REAL_STORE}?mode=ro", uri=True)) as real:
        number = real.execute("PRAGMA user_version").fetchone()[0]
        made = real.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE 'find_%' "  # the full-text table makes its own
            "ORDER BY type='trigger', type='view', type='index', rowid"
        ).fetchall()
    with closing(sqlite3.connect(to)) as con:
        for (sql,) in made:
            con.execute(sql)
        con.executescript(
            "INSERT INTO meta VALUES('backend','sqlite'),('ccc_shared_schema','1'),"
            "('holder_authority_epoch','1');"
            "INSERT INTO change(at,verb,diff) VALUES(unixepoch()-1,'import','{}');"
            f"PRAGMA user_version={int(number)}; PRAGMA journal_mode=WAL;"
        )


@pytest.fixture(name="store")
def _store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if not shutil.which("tp") or not REAL_STORE.is_file():
        pytest.skip("tp is not installed here")
    path = tmp_path / "tp.sqlite3"
    _copy_schema(path)
    monkeypatch.setenv("TP_DB_PATH", str(path))
    return path


@pytest.fixture(name="tp")
def _tp(store: Path) -> Tp:
    def run(*args: str) -> Any:
        assert os.environ["TP_DB_PATH"] == str(store)
        got = subprocess.run(  # noqa: S603
            [str(shutil.which("tp")), *args, "-j"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert got.returncode == 0, (args, got.stdout, got.stderr)
        return json.loads(got.stdout)

    run("session", "start", SRC)
    for title in ("one", "two"):
        run("add", title, "-r", "none", "-S", SRC, "-F", "none")
    run("box", "1", "-a", "[opus] **One step**: a step of it")
    run("claim", "1", "2", "1/B1", "-S", SRC)
    return run


@pytest.fixture(name="res")
def _res(monkeypatch: pytest.MonkeyPatch) -> res_mod.Reservations:
    def spawn(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        del lock_fd
        got = subprocess.run(  # noqa: S603
            [str(shutil.which("tp")), *argv],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return got.returncode, got.stdout, got.stderr

    monkeypatch.setattr(res_mod, "spawn_tp", spawn)
    return res_mod.Reservations()


def _held(tp: Tp, sid: str) -> set[str]:
    return {item["name"] for item in tp("held", "-S", sid)["items"][0]["items"]}


def _reserve(res: res_mod.Reservations, transfer: str = "t1", target: str = NEW) -> Any:
    return res.reserve(transfer=transfer, source=SRC, target=target, generation="G", role="clean")


def test_reserve_and_release_are_proven_against_the_installed_tp(
    store: Path, tp: Tp, res: res_mod.Reservations
) -> None:
    """Once, repeated, with one more claim in between, back, and back again."""
    everything = {"1", "2", "1/B1"}
    first = _reserve(res)
    assert first.ok, first.error
    assert _held(tp, NEW) == everything and not _held(tp, SRC)
    with closing(sqlite3.connect(store)) as con:  # tp prints no end of a transfer
        ends = [r[0] for r in con.execute("SELECT spare_until FROM claim WHERE ended IS NULL")]
    want = datetime.fromisoformat(first.expires).timestamp()
    assert len(ends) == 3 and all(abs(end - want) <= 2 for end in ends)
    assert _reserve(res).at == first.at
    tp("add", "three", "-r", "none", "-S", SRC, "-F", "none")
    tp("claim", "3", "-S", SRC)
    assert _reserve(res).ok and _held(tp, NEW) == everything | {"3"}
    assert "still keeps" in _reserve(res, "t2", OTHER).error
    tp("done", "2", "-S", NEW, "-E", "closed on purpose while it was on its way")
    tp("claim", "3", "-f", "-S", OTHER)
    assert _reserve(res).ok
    assert res.enqueue_terminal("t1", "failed") == "pending"
    assert res.release("t1").state == "released"
    assert _held(tp, SRC) == {"1", "1/B1"} and _held(tp, OTHER) == {"3"}
    got = tp("handoff", "-S", SRC, "-t", NEW, "-R", "t1", "-x")
    assert got["results"] == [] and got["changed"] is False


def test_a_claim_tp_gave_up_is_not_confirmed(
    store: Path, tp: Tp, res: res_mod.Reservations
) -> None:
    assert _reserve(res).ok
    with closing(sqlite3.connect(store)) as con:  # as if the target had not come in time
        con.execute("UPDATE claim SET spare_until=unixepoch()-5, gone_since=unixepoch()-90000")
        con.commit()
    tp("tick")
    got = _reserve(res)
    assert not got.ok and "did not go to the successor" in got.error


def test_hold_and_headless_census_read_the_installed_tp(tp: Tp) -> None:
    until = datetime.now(UTC) + timedelta(hours=5)
    token, detail = uw._default_hold(until, "restart")  # pylint: disable=protected-access
    assert token and detail == "held"
    deps = rh.HeadlessDeps()
    rows = rh._launch_rows(tp("hold", "-s"))  # pylint: disable=protected-access
    assert rows == [] and deps.which("tp")
    release = rr._default_release  # pylint: disable=protected-access
    wrong = release("h-0000000000000000")
    assert wrong != "released" and rr.release_terminal(wrong)
    assert release(token) == "released"
    assert rr.release_terminal(release(token))
