"""The in-process status-line API answers exactly like the ``ccc`` command line.

Every comparison runs the command line (``entrypoint.main``, falling through to ``cli``
where it does) under the account's environment and a frozen clock, restores the effect
files, then runs :mod:`command_center.slapi` with the same context passed explicitly while
this process's environment and clock point somewhere else entirely: stdout, the usage
caches, ``seat-full.json``, the role-mark files, the stored effort and the shared-store beat
must be identical, and nothing may land under the decoy environment.
"""

from __future__ import annotations

# pylint: disable=redefined-outer-name  # pytest fixtures
import io
import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_shared_store import SHARED_DDL

from command_center import config, entrypoint, shared_store, slapi
from command_center.store import Store

NOW = 1_900_000_000
SID_P = "sess-priv"
SID_W = "sess-work"
CWD = "/repo/slapi"
DECOY_CLOCK = NOW + 30 * 86400


class Seats:  # pylint: disable=too-few-public-methods,too-many-instance-attributes  # a bag
    """The fixture homes: two seats sharing one app home, plus the decoy environment."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.claude_home = Path(os.environ["CLAUDE_HOME"])
        self.ccc_home = Path(os.environ["CCC_HOME"])
        self.app_home = config.app_home()
        self.mark_dir = Path(os.environ["CCC_ROLE_MARK_DIR"])
        self.work = tmp_path / "claude-work"
        self.shared = tmp_path / "shared.sqlite3"
        self.decoy = tmp_path / "decoy"

    def caller(self, config_dir: str) -> entrypoint.Caller:
        return slapi.make_caller(
            config_dir, str(self.claude_home), str(self.ccc_home), str(self.mark_dir)
        )


def _payload(sid: str, seven: float, **extra: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "session_id": sid,
        "cwd": CWD,
        "rate_limits": {
            "five_hour": {"used_percentage": 12.5, "resets_at": NOW + 3 * 3600},
            "seven_day": {"used_percentage": seven, "resets_at": NOW + 4 * 86400},
        },
    }
    payload.update(extra)
    return payload


def _registry(home: Path, sid: str, status: str) -> None:
    sessions = home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    entry = {"pid": os.getpid(), "sessionId": sid, "cwd": CWD, "status": status, "updatedAt": 5}
    (sessions / f"{os.getpid()}-{sid}.json").write_text(json.dumps(entry), encoding="utf-8")


def _shared_store(seats: Seats) -> None:
    """A shared store holding both sessions with a stale beat; epoch 1 pinned."""
    with Store(config.db_path()) as store:
        shared_store.ensure_private(store.conn)
        store.conn.execute("INSERT INTO shared_store_pins (key, value) VALUES ('epoch', '1')")
        store.conn.commit()
    conn = sqlite3.connect(seats.shared)
    conn.executescript(SHARED_DDL)
    for thread, sid in (("t1", SID_P), ("t2", SID_W)):
        conn.execute(
            "INSERT INTO ccc_threads (thread_id, kind, root_session, created_at) "
            "VALUES (?, 'ccc', ?, 1)",
            (thread, sid),
        )
        conn.execute(
            "INSERT INTO ccc_sessions (session_id, thread_id, generation, started_at, last_beat)"
            " VALUES (?, ?, 0, 1, 1)",
            (sid, thread),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def seats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Seats:
    """Two seats (private = default, work), a staff-adopted work session, a shared store."""
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: config.parse_claude_accounts(config.load_config().claude_accounts),
    )
    monkeypatch.delenv("CCC_NO_FASTPATH", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    staff = tmp_path / "staff" / "mail-agent"
    staff.mkdir(parents=True)
    (staff / "agent.yaml").write_text(
        'schema_version: 1\nname: mail-agent\nsymbol: "📧"\nglyph: "\\uf198"\n'
        "tab_name: mail desk\n",
        encoding="utf-8",
    )
    roles = tmp_path / "tp-cache" / "session-role"
    roles.mkdir(parents=True)
    (roles / SID_W).write_text("mail-agent\n", encoding="utf-8")
    monkeypatch.setenv("TP_STAFF_ROOT", str(tmp_path / "staff"))
    monkeypatch.setenv("TP_CACHE_DIR", str(tmp_path / "tp-cache"))
    monkeypatch.setenv("CCC_HOME", str(tmp_path / "ccc-home"))
    config.invalidate_config_cache()
    built = Seats(tmp_path)
    built.work.mkdir()
    built.app_home.mkdir(parents=True, exist_ok=True)
    (built.app_home / "config.toml").write_text(
        f'claude_accounts = ["private={built.claude_home}", "work={built.work}"]\n'
        'claude_account_emails = ["private=me@example.com", "work=job@example.com"]\n'
        f'shared_store_path = "{built.shared}"\n',
        encoding="utf-8",
    )
    config.invalidate_config_cache()
    with Store(config.db_path()) as store:
        for sid, aim in ((SID_P, "ship the private thing"), (SID_W, "answer mail")):
            store.ensure(sid, cwd=CWD)
            store.set_aim(sid, aim)
        store.set_subgoals(SID_P, ["one", "two"])
    _registry(built.claude_home, SID_P, "busy")
    _registry(built.work, SID_W, "waiting")
    _shared_store(built)
    return built


# ---- the two runners --------------------------------------------------------------------


def _cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    *,
    config_dir: str,
    now: int,
    stdin: str = "",
) -> str:
    """``ccc <argv>`` in-process under *config_dir*'s environment at *now*; its stdout."""
    capsys.readouterr()
    with monkeypatch.context() as patch:
        if config_dir:
            patch.setenv("CLAUDE_CONFIG_DIR", config_dir)
        else:
            patch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        patch.setattr(time, "time", lambda: float(now))
        patch.setattr(sys, "stdin", io.StringIO(stdin))
        code = entrypoint.main(argv)
    captured = capsys.readouterr()
    assert (code, captured.err) == (0, "")
    return captured.out


@contextmanager
def _decoy_env(seats: Seats, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """This process's environment and clock point elsewhere: the API must not read them."""
    with monkeypatch.context() as patch:
        patch.setenv("CLAUDE_CONFIG_DIR", str(seats.decoy / "config"))
        patch.setenv("CLAUDE_HOME", str(seats.decoy / "claude"))
        patch.setenv("CCC_HOME", str(seats.decoy / "ccc"))
        patch.setenv("CCC_ROLE_MARK_DIR", str(seats.decoy / "marks"))
        patch.setattr(time, "time", lambda: float(DECOY_CLOCK))
        patch.setattr(sys, "stdin", io.StringIO("decoy stdin"))
        yield
    assert not seats.decoy.exists()


def _efforts(seats: Seats) -> dict[str, str]:
    conn = sqlite3.connect(seats.app_home / "state.db")
    try:
        rows = conn.execute("SELECT session_id, COALESCE(effort, '') FROM sessions").fetchall()
    finally:
        conn.close()
    return dict(rows)


def _beats(seats: Seats) -> dict[str, int]:
    conn = sqlite3.connect(seats.shared)
    try:
        return dict(conn.execute("SELECT session_id, last_beat FROM ccc_sessions").fetchall())
    finally:
        conn.close()


def _effects(seats: Seats) -> dict[str, Any]:
    """Every write the status line makes: app-home files, role marks, effort, beats."""
    files: dict[str, bytes] = {}
    for folder in (seats.app_home, seats.mark_dir):
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                if path.is_file() and not path.name.startswith(("state.db", "config.toml")):
                    files[str(path)] = path.read_bytes()
    return {"files": files, "effort": _efforts(seats), "beat": _beats(seats)}


def _restore(seats: Seats, snapshot: dict[str, Any]) -> None:
    for name in _effects(seats)["files"]:
        Path(name).unlink()
    for name, data in snapshot["files"].items():
        Path(name).write_bytes(data)
    with Store(seats.app_home / "state.db") as store:
        for sid, effort in snapshot["effort"].items():
            store.update_fields(sid, effort=effort)
    conn = sqlite3.connect(seats.shared)
    conn.executemany(
        "UPDATE ccc_sessions SET last_beat = ? WHERE session_id = ?",
        [(beat, sid) for sid, beat in snapshot["beat"].items()],
    )
    conn.commit()
    conn.close()


# ---- statusline --capture-usage ---------------------------------------------------------


def test_both_seats_interleaved_in_one_interpreter(
    seats: Seats, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Private (CLAUDE_CONFIG_DIR unset), work and an unknown account, interleaved."""
    work, unknown = str(seats.work), str(seats.tmp / "nowhere")
    steps: list[tuple[str, str, dict[str, Any], int]] = [
        ("", SID_P, _payload(SID_P, 99.0), NOW),
        (work, SID_W, _payload(SID_W, 6.0, effort="high"), NOW + 3),
        ("", SID_P, _payload(SID_P, 99.0), NOW + 6),
        (unknown, SID_P, _payload(SID_P, 1.0), NOW + 9),
        (work, SID_W, _payload(SID_W, 7.0, model={"effort": "low"}), NOW + 70),
        ("", SID_P, _payload(SID_P, 99.5), NOW + 75),
    ]
    start = _effects(seats)
    expected = []
    for config_dir, sid, payload, now in steps:
        argv = ["statusline", "--session", sid, "--capture-usage"]
        out = _cli(
            monkeypatch, capsys, argv, config_dir=config_dir, now=now, stdin=json.dumps(payload)
        )
        expected.append((out, _effects(seats)))
    _restore(seats, start)
    assert _effects(seats) == start
    got = []
    with _decoy_env(seats, monkeypatch):
        for config_dir, sid, payload, now in steps:
            out = slapi.statusline(seats.caller(config_dir), payload, now, session_id=sid)
            got.append((out, _effects(seats)))
    # Both SID_W samples carry an effort, which the command line answers through ``cli``:
    # ``cli`` never beats, the API beats as the fast path does (the effect job's beat).
    api_beats = [effects["beat"].pop(SID_W) for _out, effects in got]
    cli_beats = {effects["beat"].pop(SID_W) for _out, effects in expected}
    assert got == expected
    assert cli_beats == {1}
    assert api_beats == [1, (NOW + 3) * 1000, *[(NOW + 3) * 1000] * 2, *[(NOW + 70) * 1000] * 2]
    final = expected[-1][1]
    assert final["effort"][SID_W] == "low"
    assert final["beat"] == {SID_P: (NOW + 75) * 1000}
    assert final["files"][str(seats.mark_dir / SID_W)] == "\uf198\n".encode()
    assert "⇄ cpriv 99.5 % weekly: the next relay moves to cwork (7 %)" in expected[-1][0]
    assert "waiting_input" in expected[1][0] and "working" in expected[0][0]  # live registry
    assert "⚠ cpriv at or above 98 %, no fresh reading below it for cwork" in expected[0][0]
    assert "🎭 mail" in expected[1][0]  # the role marker of the adopted work session
    seat_doc = json.loads(final["files"][str(seats.app_home / "seat-full.json")])
    assert seat_doc["accounts"]["private"]["full"] is True


def test_session_from_payload_and_no_session(
    seats: Seats, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No ``--session``: the payload names it; no id anywhere: the usage write only."""
    for payload in (_payload(SID_P, 40.0), {"rate_limits": _payload("", 40.0)["rate_limits"]}):
        start = _effects(seats)
        argv = ["statusline", "--capture-usage"]
        out = _cli(monkeypatch, capsys, argv, config_dir="", now=NOW, stdin=json.dumps(payload))
        cli_effects = _effects(seats)
        _restore(seats, start)
        with _decoy_env(seats, monkeypatch):
            assert slapi.statusline(seats.caller(""), payload, NOW) == out
        assert _effects(seats) == cli_effects
        assert bool(out) == ("session_id" in payload)


def test_display_and_effects_split(
    seats: Seats, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``display`` = ``--session`` without capture and writes nothing; ``run_effects`` = the
    writes of a capture without the text."""
    caller = seats.caller(str(seats.work))
    start = _effects(seats)
    plain = _cli(
        monkeypatch, capsys, ["statusline", "--session", SID_W], config_dir=str(seats.work), now=NOW
    )
    _restore(seats, start)
    with _decoy_env(seats, monkeypatch):
        assert slapi.display(caller, SID_W, NOW) == plain
    assert _effects(seats) == start
    payload = _payload(SID_W, 99.0, effort="xhigh")
    argv = ["statusline", "--session", SID_W, "--capture-usage"]
    _cli(monkeypatch, capsys, argv, config_dir=str(seats.work), now=NOW, stdin=json.dumps(payload))
    captured = _effects(seats)
    _restore(seats, start)
    with _decoy_env(seats, monkeypatch):
        doc = slapi.run_effects(caller, payload, NOW, session_id=SID_W)
    got = _effects(seats)
    assert (got["beat"].pop(SID_W), captured["beat"].pop(SID_W)) == (NOW * 1000, 1)  # cli: none
    assert got == captured
    assert doc is not None and doc["accounts"]["work"]["full"] is True
    assert captured["effort"][SID_W] == "xhigh"


def test_out_of_order_samples_never_move_a_clock_back(seats: Seats) -> None:
    """An older sample after a newer one: usage, seat-full, beat and effort stay forward."""
    caller = seats.caller("")
    newer = _payload(SID_P, 100.0, effort="high")
    older = _payload(SID_P, 100.0, effort="low")
    slapi.run_effects(caller, newer, NOW + 600, session_id=SID_P)
    usage_file = seats.app_home / "usage.json"
    first = json.loads(usage_file.read_text(encoding="utf-8"))
    seat_first = json.loads((seats.app_home / "seat-full.json").read_text(encoding="utf-8"))
    assert first["captured_at"] == NOW + 600
    assert first["full_since"] == {"seven_day": NOW + 600}
    slapi.run_effects(caller, older, NOW + 100, session_id=SID_P)
    second = json.loads(usage_file.read_text(encoding="utf-8"))
    assert second["captured_at"] == NOW + 600
    assert second["full_since"] == {"seven_day": NOW + 600}
    seat_second = json.loads((seats.app_home / "seat-full.json").read_text(encoding="utf-8"))
    assert seat_second["at"] == seat_first["at"] == NOW + 600
    assert _beats(seats)[SID_P] == (NOW + 600) * 1000
    assert _efforts(seats)[SID_P] == "high"
    slapi.run_effects(caller, older, NOW + 700, session_id=SID_P)  # newer again: applied
    assert _efforts(seats)[SID_P] == "low"
    assert _beats(seats)[SID_P] == (NOW + 700) * 1000


def test_older_window_does_not_overwrite_a_newer_figure(seats: Seats) -> None:
    caller = seats.caller(str(seats.work))
    slapi.run_effects(caller, _payload(SID_W, 30.0), NOW + 50)
    slapi.run_effects(caller, _payload(SID_W, 20.0), NOW + 10)
    files = list(seats.app_home.glob("usage-work-*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["captured_at"] == NOW + 50
    assert data["seven_day"]["used_percentage"] == 30.0


# ---- parked countdown --------------------------------------------------------------------


@pytest.mark.parametrize("offset", [2 * 3600, -30, -3600])
def test_parked_countdown_uses_the_passed_clock(
    offset: int,
    seats: Seats,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Store(config.db_path()) as store:
        store.update_fields(SID_P, fire_at=NOW + offset)
        store.ensure("draft-1", cwd=CWD)
        store.update_fields("draft-1", draft=True, fire_at=NOW + offset + 3600)
    argv = ["statusline", "--session", SID_P]
    out = _cli(monkeypatch, capsys, argv, config_dir="", now=NOW)
    with _decoy_env(seats, monkeypatch):
        got = slapi.display(seats.caller(""), SID_P, NOW)
        later = slapi.display(seats.caller(""), SID_P, NOW + 6 * 3600)
    assert got == out
    assert "⏳ parked prompt for THIS session" in got
    assert later != got and "overdue" in later


# ---- aim bar -----------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["bar", "plain", "statusline"])
def test_aim_text_matches_ccc_aim(
    fmt: str, seats: Seats, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for sid in (SID_P, SID_W, "untracked"):
        argv = ["aim", "--session", sid, "--format", fmt]
        out = _cli(monkeypatch, capsys, argv, config_dir="", now=NOW)
        with _decoy_env(seats, monkeypatch):
            assert slapi.aim_text(seats.caller(str(seats.work)), sid, fmt) == out


def test_missing_store_is_unsupported_before_any_write(
    seats: Seats, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = slapi.make_caller("", str(seats.claude_home), str(seats.tmp / "fresh"), "")
    with _decoy_env(seats, monkeypatch):
        with pytest.raises(slapi.Unsupported):
            slapi.aim_text(empty, SID_P)
        with pytest.raises(slapi.Unsupported):
            slapi.statusline(empty, _payload(SID_P, 40.0), NOW, session_id=SID_P)
    assert not (seats.tmp / "fresh").exists()


def test_live_conflict_is_unsupported(seats: Seats) -> None:
    _registry(seats.work, SID_P, "busy")  # the private session live under work too
    with pytest.raises(slapi.Unsupported):
        slapi.statusline(seats.caller(""), _payload(SID_P, 40.0), NOW, session_id=SID_P)
    assert not (seats.app_home / "usage.json").exists()


# ---- glyph -------------------------------------------------------------------------------


def _login(folder: Path, email: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"oauthAccount": {"emailAddress": email}}
    (folder / ".claude.json").write_text(json.dumps(payload), encoding="utf-8")


def test_glyph_matches_print_glyph_and_follows_identity_drift(
    seats: Seats, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Path.home()
    _login(home, "me@example.com")
    _login(seats.work, "job@example.com")
    dirs = {"": "🏠", str(seats.work): "💼", str(seats.tmp / "nowhere"): ""}

    def check() -> dict[str, str]:
        seen = {}
        for config_dir in dirs:
            argv = ["statusline", "--print-glyph"]
            out = _cli(monkeypatch, capsys, argv, config_dir=config_dir, now=NOW)
            with _decoy_env(seats, monkeypatch):
                monkeypatch.setenv("HOME", str(home))  # HOME is the daemon's own, by contract
                assert slapi.print_glyph(seats.caller(config_dir)) == out
            seen[config_dir] = out
        return seen

    assert check() == dirs
    _login(seats.work, "me@example.com")  # a bare /login in the work tab: drift
    drifted = check()
    assert drifted[str(seats.work)] == "🏠"
    (seats.app_home / "config.toml").write_text(
        f'claude_accounts = ["private={seats.claude_home}"]\n', encoding="utf-8"
    )
    config.invalidate_config_cache()
    assert set(check().values()) == {""}  # single-account mode: no badge


# ---- the context -------------------------------------------------------------------------


def test_caller_from_env_and_validation(seats: Seats) -> None:
    env = {
        "CLAUDE_CONFIG_DIR": str(seats.work),
        "CCC_HOME": str(seats.ccc_home),
        "PATH": "/usr/bin",
    }
    caller = slapi.caller_from_env(env)
    assert (caller.config_dir, caller.claude_home, caller.ccc_home, caller.role_mark_dir) == (
        str(seats.work),
        "",
        str(seats.ccc_home),
        "",
    )
    assert caller.app_home() == str(seats.app_home)
    assert caller.mark_dir() == Path.home() / ".cache" / "ccc-role-mark"
    with pytest.raises(ValueError, match="CLAUDE_CONFIG_DIR"):
        slapi.make_caller("relative/dir")
    with pytest.raises(ValueError, match="aim format"):
        slapi.aim_text(caller, SID_P, "wide")


@pytest.mark.usefixtures("seats")
def test_command_line_kill_switch_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``CCC_NO_FASTPATH=1`` still sends the command line to ``cli``, same bytes."""
    argv = ["statusline", "--session", SID_P]
    fast = _cli(monkeypatch, capsys, argv, config_dir="", now=NOW)
    monkeypatch.setenv("CCC_NO_FASTPATH", "1")
    calls: list[list[str]] = []
    real = entrypoint.StatuslinePlan

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(list(args[:1]))
        return real(*args, **kwargs)

    monkeypatch.setattr(entrypoint, "StatuslinePlan", spy)
    assert _cli(monkeypatch, capsys, argv, config_dir="", now=NOW) == fast
    assert not calls
