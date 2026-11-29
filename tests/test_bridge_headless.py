"""``ccc headless [-m SECS] [-j]`` — live headless runs with their API-key seat (tp#1431 B2).

Fixture registry directories under ``tmp_path``, an injected ``{pid: ppid}`` ps table, an
injected liveness probe and fake markers: no real ``ps``, registry or marker is touched.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from command_center import bridge_cli, bridge_headless, cli, config
from command_center.bridge_json import iso

NOW_MS = 1_800_000_000_000
STARTED_MS = NOW_MS - 600_000  # ten minutes old
STARTED_S = STARTED_MS // 1000

SDK_PID = 500
# 500 (claude -p) → 400 (secret-run) → 300 (procguard) → 200 (wrapper) → 1
TREE = {500: 400, 400: 300, 300: 200, 200: 1}
ALIVE = {500, 400, 300, 200}


def _entry(
    home: Path,
    pid: int,
    sid: str,
    *,
    entrypoint: str = "sdk-cli",
    started: int = STARTED_MS,
    cwd: str = "/repo/x",
) -> None:
    sessions = home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    record = {
        "pid": pid,
        "sessionId": sid,
        "cwd": cwd,
        "entrypoint": entrypoint,
        "kind": "interactive",
        "startedAt": started,
        "updatedAt": started,
        "status": "busy",
    }
    (sessions / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")


def _marker(live: Path, pid: int, **fields: Any) -> None:
    live.mkdir(parents=True, exist_ok=True)
    record = {"pid": pid, "started": STARTED_S - 2, "caller": "ai.py", "tp": 1431}
    record.update(fields)
    (live / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture(name="home")
def fixture_home(tmp_path: Path) -> Path:
    return tmp_path / "claude-home"


@pytest.fixture(name="live")
def fixture_live(tmp_path: Path) -> Path:
    return tmp_path / "live"


def _runs(
    home: Path,
    live: Path,
    *,
    tree: dict[int, int] | None = None,
    alive: set[int] | None = None,
    min_age: int = 60,
) -> list[dict[str, Any]]:
    table = TREE if tree is None else tree
    living = ALIVE if alive is None else alive
    data = bridge_headless.headless_runs(
        min_age=min_age,
        homes={"private": home},
        live_dir=live,
        ps_reader=lambda: table,
        alive=lambda pid: pid in living,
        now_ms=NOW_MS,
    )
    return list(data["runs"])


def _one(runs: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(runs) == 1, runs
    return runs[0]


def test_marker_three_levels_up_gives_seat_and_tp(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _marker(live, 200, item="anthropic-api-sdsc")
    transcript = home / "projects" / "-repo-x" / "sid-a.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n", encoding="utf-8")
    run = _one(_runs(home, live))
    assert run == {
        "session_id": "sid-a",
        "pid": SDK_PID,
        "cwd": "/repo/x",
        "config_dir": str(home),
        "account": "private",
        "started_at": iso(STARTED_MS),
        "transcript": str(transcript),
        "apikey": {"item": "anthropic-api-sdsc", "seat": "apiwork", "tp": 1431, "caller": "ai.py"},
    }


def test_no_transcript_is_null(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    run = _one(_runs(home, live))
    assert run["transcript"] is None
    assert run["apikey"] is None  # no marker at all


def test_entry_younger_than_min_age_is_dropped(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-young", started=NOW_MS - 30_000)
    assert not _runs(home, live, min_age=60)
    assert [r["session_id"] for r in _runs(home, live, min_age=10)] == ["sid-young"]


def test_cli_entry_is_dropped(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-cli", entrypoint="cli")
    assert not _runs(home, live)


def test_dead_pid_is_dropped(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-dead")
    assert not _runs(home, live, alive={400, 300, 200})


def test_stale_marker_with_dead_pid_is_ignored(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _marker(live, 200, item="anthropic-api-private", started=STARTED_S - 86_400 * 40)
    run = _one(_runs(home, live, alive={500, 400, 300}))
    assert run["apikey"] is None


def test_marker_newer_than_run_is_ignored(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _marker(live, 200, item="anthropic-api-private", started=STARTED_S + 6)
    run = _one(_runs(home, live))
    assert run["apikey"] is None


def test_marker_within_slack_counts(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _marker(live, 200, item="anthropic-api-private", started=STARTED_S + 5)
    run = _one(_runs(home, live))
    assert run["apikey"]["seat"] == "apipriv"


def test_walk_stops_at_an_interactive_claude_ancestor(home: Path, live: Path) -> None:
    # 500 (claude -p) → 450 (shell) → 400 (interactive claude) → 300 → 200 (its wrapper)
    _entry(home, SDK_PID, "sid-p")
    _entry(home, 400, "sid-tab", entrypoint="cli")
    _marker(live, 200, item="anthropic-api-private")
    tree = {500: 450, 450: 400, 400: 300, 300: 200, 200: 1}
    runs = _runs(home, live, tree=tree, alive={500, 450, 400, 300, 200})
    assert [r["session_id"] for r in runs] == ["sid-p"]
    assert runs[0]["apikey"] is None


def test_plan_item_gives_seat_null(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _marker(live, 200, item="plan")
    run = _one(_runs(home, live))
    assert run["apikey"] == {"item": "plan", "seat": None, "tp": 1431, "caller": "ai.py"}


def test_ps_failure_gives_null_for_all_runs(home: Path, live: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    _entry(home, 600, "sid-b")
    _marker(live, 200, item="anthropic-api-sdsc")
    data = bridge_headless.headless_runs(
        homes={"private": home},
        live_dir=live,
        ps_reader=lambda: None,
        alive=lambda pid: pid in {500, 600, 200},
        now_ms=NOW_MS,
    )
    assert [r["apikey"] for r in data["runs"]] == [None, None]


def test_read_ps_parents_failure_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="ps", timeout=2)

    monkeypatch.setattr(bridge_headless.subprocess, "run", boom)
    assert bridge_headless.read_ps_parents() is None


def test_missing_marker_directory_gives_null(home: Path, tmp_path: Path) -> None:
    _entry(home, SDK_PID, "sid-a")
    run = _one(_runs(home, tmp_path / "no-such-dir"))
    assert run["apikey"] is None


def test_live_dir_default_is_the_config_key() -> None:
    assert config.DEFAULTS["claude_apikey_live_dir"] == "~/.local/state/claude-apikey/live"
    assert config.Config().claude_apikey_live_dir == config.DEFAULTS["claude_apikey_live_dir"]


def test_unknown_item_is_its_own_seat_capped() -> None:
    assert bridge_headless.seat_of("x" * 40) == "x" * bridge_headless.SEAT_MAX
    assert bridge_headless.seat_of(None) is None


def test_envelope_matches_bridge_json_schema(
    home: Path,
    live: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _entry(home, SDK_PID, "sid-a", started=1)  # epoch-old: past any -m
    _marker(live, 200, item="anthropic-api-sdsc", started=0)
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"work": home})
    monkeypatch.setattr(bridge_headless, "read_ps_parents", lambda: TREE)
    monkeypatch.setattr(bridge_headless.livestatus, "pid_alive", lambda pid: pid in ALIVE)
    cfg = config.load_config()
    monkeypatch.setattr(cfg, "claude_apikey_live_dir", str(live))
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    assert "headless" in bridge_cli.JSON_COMMANDS
    code = cli.main(["headless", "-j", "-m", "0"])
    out, _err = capsys.readouterr()
    assert code == 0
    env = json.loads(out)
    assert set(env) == {"schema_version", "ok", "data", "error"}
    assert env["schema_version"] == 1
    assert env["ok"] is True
    assert env["error"] is None
    assert set(env["data"]) == {"runs", "min_age_sec", "as_of"}
    run = _one(env["data"]["runs"])
    assert run["account"] == "work"
    assert run["apikey"]["seat"] == "apiwork"


def test_bad_min_age_is_a_usage_envelope(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["headless", "-j", "-m", "-1"])
    assert exc.value.code == 2
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is False
    assert env["error"]["code"] == "usage"


def test_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["headless", "-h"])
    assert exc.value.code == 0
    assert "--min-age" in capsys.readouterr().out
