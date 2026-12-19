"""The stdlib-only status-line modules load no heavy module (tp#1806 B2).

``slrender``, ``rolemark``, ``livestatus``, ``usagecache`` and ``seatfull`` are what the lean
``ccc statusline`` path runs on; importing (and exercising) them in a fresh interpreter
must not pull in ``cli``, ``config``, ``models``, ``store``, ``usage``, ``park``,
``tabsymbol``, ``accounts``, ``adapters``, ``dataclasses``, ``argparse``, rich or textual.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from leanprobe import child_pythonpath, forbidden

LEAN = ("slrender", "rolemark", "livestatus", "usagecache", "seatfull")

_PROBE = """
import json, sys
from pathlib import Path
from command_center import livestatus, rolemark, seatfull, slrender, usagecache
tmp = Path(sys.argv[2])
livestatus.derive_status_value(("busy", True), None)
livestatus.find_transcript([tmp / "projects"], "/repo", "sid")
livestatus.halt_record(livestatus.tail_records(tmp / "missing.jsonl"))
usagecache.write_usage(
    {"five_hour": {"used_percentage": 1, "resets_at": 4102444800}},
    account="private",
    app_home=tmp / "app",
    account_dir=tmp / "claude",
)
usagecache.account_from_env(usagecache.parse_claude_accounts([]))
dirs = {"private": tmp / "claude"}
doc = seatfull.refresh(tmp / "app", dirs, 98, ["seven_day"], 4102444000)
seatfull.statusline_row(tmp / "app", dirs, (98, ["seven_day"]), "private", now=4102444000, doc=doc)
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(sorted(sys.modules), fh)
"""


def test_lean_modules_load_no_heavy_module(tmp_path: Path) -> None:
    report = tmp_path / "modules.json"
    env = {k: v for k, v in os.environ.items() if k not in {"CCC_HOME", "CLAUDE_HOME"}}
    env.update(
        PYTHONPATH=child_pythonpath(env),
        HOME=str(tmp_path),
        CLAUDE_HOME=str(tmp_path / "claude"),
    )
    subprocess.run(
        [sys.executable, "-c", _PROBE, str(report), str(tmp_path)],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
        check=True,
    )
    modules = json.loads(report.read_text(encoding="utf-8"))
    assert all(f"command_center.{name}" in modules for name in LEAN)
    assert (tmp_path / "app" / "usage.json").is_file()  # the probe really wrote
    assert (tmp_path / "app" / "seat-full.json").is_file()
    assert [m for m in modules if forbidden(m)] == []


def test_forbidden_matcher_spares_usagecache() -> None:
    assert not forbidden("command_center.usagecache")
    assert forbidden("command_center.usage")
    assert forbidden("command_center.adapters.claude")
    assert forbidden("rich.text")


_NOT_ITERM_PROBE = """
import argparse, contextlib, io, json, sys
from command_center import await_eval, snapshot, tabrelease, tabsymbol, update_window
from command_center import ghostty_diagnose as gd
from command_center.store import Store
with Store() as store:
    channels = await_eval.record_channel_health(store, 1_000)
deps = gd.DiagnoseDeps(
    installed=lambda: True,
    running=lambda: True,
    apple_event=lambda _s, _t: gd.AppleEvent(0, "ok 0\\n"),
)
real = gd.run
gd.run = lambda args: real(args, deps)
args = argparse.Namespace(diagnose=True, plist=False, pane="", json=True)
with contextlib.redirect_stdout(io.StringIO()):
    diagnose_rc = update_window.run(args)
out = {
    "diagnose": diagnose_rc,
    "channels": channels,
    "heal": tabsymbol.heal_renamed_tabs_once(),
    "watch": tabsymbol.watch(iterations=0),
    "probe": update_window._default_probe()["outcome"],
    "panes": tabrelease._reliable_panes()[1],
    "layout": snapshot._capture()["layout"],
    "modules": sorted(sys.modules),
}
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(out, fh)
"""


@pytest.mark.slow(reason="a fresh interpreter imports the store, adapters and snapshot")
def test_a_ghostty_launcher_never_imports_the_iterm_modules(tmp_path: Path) -> None:
    """tp#3467 B9: under ``launcher = "ghostty"`` the badge watcher, the update-window
    probe and its ``-D`` diagnose, the tab-release sweep, the await channel probe and the
    snapshot capture never load ``iterm_api``,
    ``iterm_conn``, ``iterm_diagnose`` or the ``iterm2`` package."""
    report = tmp_path / "report.json"
    (tmp_path / "command-center").mkdir()
    (tmp_path / "command-center" / "config.toml").write_text(
        'launcher = "ghostty"\n', encoding="utf-8"
    )
    env = {k: v for k, v in os.environ.items() if k not in {"CCC_HOME", "CLAUDE_HOME"}}
    env.update(
        PYTHONPATH=child_pythonpath(env),
        HOME=str(tmp_path),
        CCC_HOME=str(tmp_path),
        CLAUDE_HOME=str(tmp_path / "claude"),
    )
    subprocess.run(
        [sys.executable, "-c", _NOT_ITERM_PROBE, str(report)],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
        check=True,
    )
    got = json.loads(report.read_text(encoding="utf-8"))
    assert (got["heal"], got["watch"], got["probe"]) == (0, 0, "not_iterm")
    assert got["diagnose"] == 0  # ``update-window -D`` took the Ghostty branch
    assert (got["panes"], got["layout"]) == ("launcher is not iTerm", "sessions")
    assert got["channels"] is None  # the await poller starts no iTerm2 API probe child
    iterm = {
        "command_center.iterm_api",
        "command_center.iterm_conn",
        "command_center.iterm_diagnose",
    }
    assert [m for m in got["modules"] if m in iterm or m.split(".")[0] == "iterm2"] == []
