"""One lock per recurring part: of two runs at once the second writes nothing, and the
single steps of the housekeeper add up to one whole pass."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from awaitstub import arm_sources
from windowstub import Fake

from command_center import (
    await_eval,
    cli,
    codex_ledger,
    config,
    daemon,
    partlock,
    quota_probe,
    update_window,
    usage,
)
from command_center.await_store import SourceSpec
from command_center.bridge_store import Delivery, Input
from command_center.store import Store

HOUR = 3600
CMD = SourceSpec(kind="cmd", spec={"cmd": "true"}, watermark="")


def _rows(home: Path) -> dict[str, list[Any]]:
    """Every row of every table under *home*; an instant of the last minutes reads "now"."""
    now = time.time()

    def plain(value: Any) -> Any:
        if isinstance(value, (int, float)):
            if abs(value - now) < 300 or abs(value / 1000 - now) < 300:
                return "now"
        return value

    with Store(home / "command-center" / "state.db") as store:
        names = [
            r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        return {
            name: sorted(
                repr([plain(v) for v in row]) for row in store.conn.execute(f"SELECT * FROM {name}")
            )
            for name in names
        }


@pytest.fixture(name="home")
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A store with work for the steps: each row below is changed by exactly one of them."""
    claude = tmp_path / "claude"
    (claude / "sessions").mkdir(parents=True)
    (claude / "sessions" / "111.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "new", "cwd": "/repo", "entrypoint": "cli"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_HOME", str(claude))
    monkeypatch.setenv("CCC_HOME", str(tmp_path / "ccc-home"))
    monkeypatch.setattr(await_eval, "config_notifier", lambda: lambda _title, _message: None)
    monkeypatch.setattr(await_eval, "_default_channel_probe", lambda: {"checked_at": 1})
    monkeypatch.setattr(daemon, "notify", lambda *_a, **_k: None)
    now = int(time.time())
    with Store() as store:
        store.ensure("junk", cwd="/")  # sessions: pruned; `new` above gets its row
        store.ensure("checked", cwd=str(tmp_path))  # sessions: its check passes
        store.update_fields("checked", aim="an aim", done_check_cmd="true", next_step="x")
        store.ensure("late", cwd="/repo")  # prompts: its await group runs out
        store.update_fields("late", aim="another aim", keep=True)
        arm_sources(store, CMD, now=now - 90 * HOUR, session_id="late", until=now - 80 * HOUR)
        old = (now - 7 * HOUR) * 1000
        store.insert_delivery(  # deliveries: its sender is gone
            Delivery("d1", "late", created_at=old, updated_at=old)
        )
        store.insert_input(Input("i1", "late", created_at=old))  # inputs: never matched
    return tmp_path / "ccc-home"


def test_the_steps_one_by_one_leave_the_rows_of_one_whole_pass(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: work that belongs to no step would stop once only steps are started."""
    before = _rows(home)
    other = tmp_path / "ccc-steps"
    shutil.copytree(home, other)
    assert cli.main(["daemon"]) == 0
    monkeypatch.setenv("CCC_HOME", str(other))
    changed_by = {}
    for step in daemon.STEPS:
        was = _rows(other)
        assert cli.main(["daemon", "-O", step]) == 0
        changed_by[step] = {name for name, rows in _rows(other).items() if rows != was[name]}
    assert _rows(other) == _rows(home) != before
    assert changed_by["sessions"] >= {"sessions"}
    assert "deliveries" in changed_by["deliveries"]
    assert changed_by["inputs"] == {"inputs"}
    assert "await_groups" in changed_by["prompts"]


@pytest.mark.parametrize("argv", [["-O", ""], ["-O", "figures,nope"], ["-O", "tabs", "--loop"]])
def test_a_wrong_step_never_becomes_a_whole_pass(
    argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: an empty or misspelt step must not start the full housekeeper."""
    monkeypatch.setattr(daemon, "run_once", lambda **_k: pytest.fail("a pass ran"))
    monkeypatch.setattr(daemon, "run_loop", lambda _s: pytest.fail("the loop ran"))
    try:
        code = cli.main(["daemon", *argv])
    except SystemExit as exc:
        code = int(exc.code or 0)
    assert code == 2


def test_a_second_housekeeper_writes_nothing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: ``ccc daemon`` by hand ran beside the timed one."""
    before = _rows(home)
    with partlock.hold(partlock.HOUSEKEEPER) as held:
        assert held
        assert cli.main(["daemon"]) == 0
        assert cli.main(["daemon", "-O", "sessions"]) == 0
    assert _rows(home) == before
    assert "housekeeper.lock" in capsys.readouterr().out


def test_a_second_await_pass_writes_nothing_also_in_the_housekeeper(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: the poller and the housekeeper's own await pass ran side by side."""
    before = _rows(home)
    with partlock.hold(partlock.AWAIT):
        assert cli.main(["await", "-r"]) == 0
        assert _rows(home) == before
        assert cli.main(["daemon", "-O", "prompts"]) == 0
        assert _rows(home) == before
        with Store() as store:  # a dry run only looks, so it needs no lock
            assert not await_eval.run_pass(store, dry_run=True).busy
    assert "await.lock" in capsys.readouterr().out
    assert cli.main(["daemon", "-O", "prompts"]) == 0
    assert _rows(home) != before


def test_a_second_restart_window_tick_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: a tick by hand could park beside the timed one."""
    fake = Fake(tmp_path, datetime(2026, 12, 10, 0, 30, tzinfo=UTC))  # 01:30, in the window
    args = argparse.Namespace(force=True, dry_run=False, json=True)
    with partlock.hold(partlock.RESTART_WINDOW):
        assert update_window.run(args, fake.deps()) == 0
        assert json.loads(capsys.readouterr().out)["action"] == "busy"
        assert not fake.parks and not fake.holds and not fake.log.exists()
    update_window.run(args, fake.deps())
    assert fake.parks and fake.log.exists()


def test_a_second_quota_test_sends_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: two tests at once spent two requests and wrote two ledger rows."""
    asked: list[str] = []

    def served(model: str) -> tuple[bool, str]:
        asked.append(model)
        return True, "hi"

    monkeypatch.setattr(quota_probe, "probe_target", lambda: ("m-free", "config"))
    monkeypatch.setattr(usage, "probe_opencode_free", served)
    with partlock.hold(partlock.QUOTA_TEST):
        assert cli.main(["quota", "-P"]) == 0
    assert not asked and not codex_ledger.read_runs()
    assert "quota-test.lock" in capsys.readouterr().out
    assert cli.main(["quota", "-P"]) == 0
    assert asked == ["m-free"] and len(codex_ledger.read_runs()) == 1


def test_the_lock_is_free_after_a_kill() -> None:
    """Regression guard: a killed part must not block its successors."""
    code = (
        "import sys, time\n"
        "from command_center import partlock\n"
        "with partlock.hold(partlock.HOUSEKEEPER) as held:\n"
        "    print(held, flush=True)\n"
        "    time.sleep(60)\n"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        try:
            assert proc.stdout.readline().strip() == "True"
            with partlock.hold(partlock.HOUSEKEEPER) as held:
                assert not held
        finally:
            proc.kill()
    with partlock.hold(partlock.HOUSEKEEPER) as held:
        assert held
    assert partlock.path(partlock.HOUSEKEEPER).parent == config.app_home()
