"""The lean ``ccc aim`` path imports no heavy module (tp#1758 B4); the ``-j`` bridge commands
answer as through ``cli``, without importing it.

The byte-for-byte behaviour is pinned by ``test_aim_contract.py``; this file proves the
point of the fast path: a served ``ccc aim`` never imports ``cli``, ``config``,
``models``, ``store``, rich or textual, and a case it cannot serve still reaches ``cli``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import bridgestub
import pytest
from leanprobe import ENTRYPOINT_PROBE_HEAD, child_pythonpath

from command_center import bridge_headless, bridge_target, cli, config, entrypoint, livestatus
from command_center.store import Store

SID = "sess-entrypoint"
HEAVY = (
    "command_center.cli",
    "command_center.config",
    "command_center.models",
    "command_center.store",
    "rich",
    "textual",
    "argparse",
)

_PROBE = (
    ENTRYPOINT_PROBE_HEAD
    + """
roots = ("command_center", "rich", "textual", "argparse")
mods = sorted(m for m in sys.modules if m.split(".")[0] in roots)
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump({"code": code, "modules": mods}, fh)
"""
)


def _home(root: Path) -> Path:
    app = root / "command-center"
    app.mkdir(parents=True)
    (app / "config.toml").write_text("aim_on_main_line = true\n", encoding="utf-8")
    with Store(app / "state.db") as store:
        store.ensure(SID, cwd="/repo")
        store.set_aim(SID, "ship it: tp#1758")
        store.set_subgoals(SID, ["one", "two"])
    return root


def _probe(home: Path, tmp_path: Path, *argv: str) -> tuple[dict[str, object], bytes]:
    report = tmp_path / "report.json"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CCC_HOME", "CLAUDE_HOME"}
    }
    env.update(
        PYTHONPATH=child_pythonpath(env),
        HOME=str(home),
        CCC_HOME=str(home),
        CLAUDE_HOME=str(home),
        PATH="/usr/bin:/bin",  # `ccc sessions` must not find the real `claude`
    )
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(report), *argv],
        capture_output=True,
        env=env,
        cwd=home,
        timeout=60,
        check=True,
    )
    return json.loads(report.read_text(encoding="utf-8")), proc.stdout


@pytest.mark.parametrize("fmt", ["statusline", "plain", "bar"])
def test_served_aim_imports_no_heavy_module(tmp_path: Path, fmt: str) -> None:
    home = _home(tmp_path / "home")
    report, out = _probe(home, tmp_path, "aim", "--session", SID, "--format", fmt)
    assert report["code"] == 0
    assert out.strip()  # it answered
    modules = report["modules"]
    assert isinstance(modules, list)
    loaded = [m for m in modules if m.startswith(HEAVY)]
    assert loaded == []


@pytest.mark.parametrize(
    "argv",
    [
        ("--session=" + SID, "--format=bar"),
        ("--format", "bar", "--session", SID),
        ("--format", "plain", "--session=" + SID, "--format=bar"),
    ],
)
def test_hand_parsed_forms_serve_like_argparse(tmp_path: Path, argv: tuple[str, ...]) -> None:
    """Every accepted form is served lean, with the bytes of the canonical spelling."""
    home = _home(tmp_path / "home")
    report, out = _probe(home, tmp_path, "aim", *argv)
    canonical_report, canonical = _probe(home, tmp_path, "aim", "--session", SID, "--format", "bar")
    assert (report["code"], out) == (canonical_report["code"], canonical)
    modules = report["modules"]
    assert isinstance(modules, list)
    assert [m for m in modules if m.startswith(HEAVY)] == []


@pytest.mark.parametrize(
    "argv",
    [
        ("--session", SID, "--format", "bogus"),
        ("--sess", SID),
        ("--session",),
        ("--session", "-x"),
        ("--session", SID, "extra"),
        ("-h",),
    ],
)
def test_anything_else_reaches_argparse(tmp_path: Path, argv: tuple[str, ...]) -> None:
    """Abbreviations, bad values, help and strays get argparse's own answer from ``cli``."""
    home = _home(tmp_path / "home")
    report, _ = _probe(home, tmp_path, "aim", *argv)
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "command_center.cli" in modules
    expected = 0 if argv[0] in ("-h", "--sess") else 2
    assert report["code"] == expected


@pytest.mark.parametrize(
    ("argv", "parsed"),
    [
        ([], (None, "statusline")),
        (["--session", "s"], ("s", "statusline")),
        (["--session=s"], ("s", "statusline")),
        (["--session="], ("", "statusline")),
        (["--session", ""], ("", "statusline")),
        (["--format=plain", "--session", "a=b"], ("a=b", "plain")),
        (["--session", "a", "--session", "b"], ("b", "statusline")),
    ],
)
def test_parse_aim_argv_accepts(argv: list[str], parsed: tuple[str | None, str]) -> None:
    assert entrypoint.parse_aim_argv(argv) == parsed


@pytest.mark.parametrize(
    "argv",
    [
        ["-h"],
        ["--help"],
        ["--format"],
        ["--format", "x"],
        ["--format=x"],
        ["--format", "--session"],
        ["--session", "-1"],
        ["--session", "--format=bar"],
        ["--sess=s"],
        ["--", "--session", "s"],
        ["s"],
    ],
)
def test_parse_aim_argv_declines(argv: list[str]) -> None:
    with pytest.raises(entrypoint._Unsupported):
        entrypoint.parse_aim_argv(argv)


def test_unknown_session_db_missing_falls_back_to_cli(tmp_path: Path) -> None:
    """No DB: the fast path declines, ``cli`` answers (and creates the DB)."""
    home = tmp_path / "empty"
    home.mkdir()
    report, out = _probe(home, tmp_path, "aim", "--session", SID, "--format", "bar")
    assert report["code"] == 0
    assert out == "\x1b[38;5;244m🎯 /aim\x1b[0m\n".encode()
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "command_center.cli" in modules


def test_session_by_cwd_falls_back_to_cli(tmp_path: Path) -> None:
    """No id given or in the env: the registry lookup is ``cli``'s (nothing live here)."""
    home = _home(tmp_path / "home")
    report, out = _probe(home, tmp_path, "aim")
    assert (report["code"], out) == (0, b"")
    modules = report["modules"]
    assert isinstance(modules, list)
    assert "command_center.cli" in modules


# ---- the bridge commands (``-j``) -------------------------------------------------------

LIVE_SID = bridgestub.SID
HEADLESS_SID = "00000000-0000-4000-8000-00000000b002"
ENDED_SID = "00000000-0000-4000-8000-00000000b003"
NOW = 1_800_000_000


@pytest.fixture(name="bridge")
def _bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One live session, one headless run and a store, behind fake ``ps``, tab and clock."""
    world = bridgestub.World(tmp_path)
    world.write(bridgestub.user("go"), *bridgestub.turn_end("Finished ü."))
    monkeypatch.setattr(bridge_target, "default_deps", world.deps)
    monkeypatch.setattr(bridge_target, "listing_view", lambda *_a: (world.table(), world.panes()))
    monkeypatch.setattr(bridge_headless, "read_ps_parents", lambda: {bridgestub.PID: 1})
    monkeypatch.setattr(livestatus, "pid_alive", lambda _pid: True)
    monkeypatch.setattr(time, "time", lambda: float(NOW))
    registry = config.claude_home() / "sessions"
    registry.mkdir(parents=True)
    for sid, pid, started_by in (
        (LIVE_SID, bridgestub.PID, "cli"),
        (HEADLESS_SID, bridgestub.PID + 1, "sdk-cli"),
    ):
        entry = {"pid": pid, "sessionId": sid, "cwd": "/repo", "entrypoint": started_by}
        entry |= {"kind": "interactive", "status": "idle", "startedAt": 5, "updatedAt": 5}
        (registry / f"{pid}.json").write_text(json.dumps(entry), encoding="utf-8")
    with Store() as store:
        for sid in (LIVE_SID, ENDED_SID):
            store.ensure(sid, cwd="/repo")
            store.set_aim(sid, f"goal ü {sid[-1]}")
        store.update_fields(LIVE_SID, handed_off_from=ENDED_SID)


class _Stdin(io.StringIO):
    """A piped stdin that knows whether it was read."""

    touched = False

    def read(self, *args: Any) -> str:
        self.touched = True
        return super().read(*args)


def _ccc(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], stdin: str | None, *, fast: bool
) -> tuple[tuple[object, str, str], bool]:
    """``((exit code, stdout, stderr), cli was asked)`` of one ``ccc`` command line."""
    asked: list[list[str]] = []
    real = cli.main

    def spy(args: list[str] | None = None) -> int:
        asked.append(list(args or []))
        return real(args)

    capsys.readouterr()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CCC_NO_FASTPATH", "" if fast else "1")
        patch.setattr(cli, "main", spy)
        patch.setattr(sys, "argv", ["ccc", *argv])
        patch.setattr(sys, "stdin", None if stdin is None else _Stdin(stdin))
        try:
            code: object = entrypoint.main(list(argv))
        except SystemExit as exc:
            code = exc.code
    out, err = capsys.readouterr()
    return (code, out, err), bool(asked)


@pytest.mark.usefixtures("bridge")
@pytest.mark.parametrize(
    ("argv", "stdin", "code"),
    [
        (("sessions", "-j"), "", 0),
        (("sessions", "--json"), "", 0),
        (("inspect", "-s", LIVE_SID, "-N", "-j"), "", 0),
        (("inspect", f"--session={LIVE_SID}", "--no-llm", "--json"), "", 0),
        (("inspect", "-j", f"-s{LIVE_SID}", "-N"), None, 0),
        (("inspect", "-s", "nope", "-N", "-j"), "", 1),
        (("inspect", "-s", ENDED_SID, "-N", "-j"), "", 1),
        (("inspect", "-b", "-N", "-j"), f"{LIVE_SID}\n{ENDED_SID}\n{LIVE_SID}", 0),
        (("inspect", "--batch", "-N", "-j"), "", 2),
        (("inspect", "-b", "-N", "-j"), "nope\n", 2),
        (("inspect", "-b", "-j"), LIVE_SID, 2),
        (("inspect", "-b", "-s", LIVE_SID, "-N", "-j"), LIVE_SID, 2),
        (("headless", "-j"), "", 0),
        (("headless", "-m", "0", "-j"), "", 0),
        (("user-aims", "-j"), "", 0),
        (("user-aims", "-d", "30", "-j", "-s", ENDED_SID, "-s", "nope"), "", 0),
        (("lineage", "-s", LIVE_SID, "-j"), "", 0),
        (("lineage", "-s", ENDED_SID, "-j"), "", 0),
        (("lineage", "-s", "", "-j"), "", 2),
    ],
)
def test_bridge_fast_path_matches_cli(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], stdin: str | None, code: int
) -> None:
    """A direct answer that differs from ``cli``'s by a byte or in its exit code."""
    direct, asked_cli = _ccc(capsys, argv, stdin, fast=True)
    assert (direct, asked_cli) == (_ccc(capsys, argv, stdin, fast=False)[0], False)
    assert direct[0] == code
    first = json.loads(direct[1].splitlines()[0])
    assert first.get("ok", code == 0) is (code == 0)


@pytest.mark.usefixtures("bridge")
@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (("inspect", "-N", "-j"), 2),  # the refusal callers recognise a ccc without -b by
        (("inspect", "-b", "-N", "-j", "extra"), 2),
        (("inspect", "-b", "-N", "-j", "-x"), 2),
        (("inspect", "-b", "-N", "-j", "-h"), 0),
        (("inspect", "-b", "-N", "-jh"), 0),
        (("inspect", "-b", "-N", "-j", "-Nh"), 0),
        (("inspect", "-b", "--no", "-j"), 0),
        (("inspect", "--sess", LIVE_SID, "-N", "-j"), 0),
        (("inspect", "-s", "-j"), 2),
        (("inspect", "-b", "-N", "--json=1"), 2),
        (("inspect", "-b", "-N", "-j", "--"), 2),
        (("sessions",), 0),
        (("sessions", "-j", "--help"), 0),
        (("sessions", "-j", "--version"), 2),
        (("headless", "-j", "-m", "x"), 2),
        (("headless", "--min", "0", "-j"), 0),
        (("user-aims", "-j", "-d", "0"), 2),
        (("user-aims", "-j", "-s", "--da=5 x"), 2),
        (("lineage", "-j"), 2),
        (("draft-check", "-j"), 2),
    ],
)
def test_bridge_fast_path_leaves_the_rest_to_cli(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], code: int
) -> None:
    """Help, an abbreviation or an argv error answered by the small parser, in other words
    or after ids were taken from stdin."""
    ids = f"{LIVE_SID}\n"
    found, asked_cli = _ccc(capsys, argv, ids, fast=True)
    assert (found, asked_cli) == (_ccc(capsys, argv, ids, fast=False)[0], True)
    if argv == ("inspect", "-N", "-j"):
        message = "the following arguments are required: -s/--session"
        assert json.loads(found[1])["error"] == {"code": "usage", "message": message}
    assert found[0] == code

    untouched = _Stdin(ids)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "main", lambda args: 70 if args == list(argv) else 71)
        patch.setattr(sys, "stdin", untouched)
        assert entrypoint.main(list(argv)) == 70
    assert not untouched.touched
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("argv", "spared"),
    [
        (("sessions", "-j"), ()),
        (("inspect", "-s", LIVE_SID, "-N", "-j"), ("command_center.terminal",)),
        (("headless", "-j"), ("command_center.models", "command_center.store")),
        (("user-aims", "-j"), ("command_center.store",)),
        (("lineage", "-s", LIVE_SID, "-j"), ("command_center.terminal",)),
    ],
)
def test_bridge_fast_path_does_not_import_cli(
    tmp_path: Path, argv: tuple[str, ...], spared: tuple[str, ...]
) -> None:
    """A new import that quietly brings the cost of ``cli`` back into every start."""
    report, out = _probe(_home(tmp_path / "home"), tmp_path, *argv)
    assert json.loads(out)["schema_version"] == 1
    modules = report["modules"]
    assert isinstance(modules, list)
    unwanted = ("command_center.cli", "command_center.llmrouting", "rich", "textual", *spared)
    assert [m for m in modules if m in unwanted] == []
