"""Launch profiles: an opaque label that routes a session's ``claude`` through ONE executable.

The profile is billing-relevant identity, so it has to survive every hop and FAIL CLOSED:
the config parser + resolver, the store column + migration, the env/argv renderings in
``accounts`` / ``launch_argv`` and — the part that matters — EVERY ccc-owned launch/resume
surface, each of which must either start through the profile's executable (exporting
``CCC_LAUNCH_PROFILE``) or REFUSE before any state change. Never a bare ``claude``.
Modelled on ``tests/test_no_codex.py``; every surface is crossed with ``no_codex``.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from profilestub import LABEL, _Exec, _no_exec, _set_profiles, _tabs, _vanish, _write_exe

from command_center import (
    accounts,
    cli,
    config,
    launch_argv,
    snapshot,
    terminal,
)
from command_center.models import Session
from command_center.store import Store


# --------------------------------------------------------------------------- #
# config: parsing and refusals
# --------------------------------------------------------------------------- #
def test_default_is_inert() -> None:
    assert not config.DEFAULTS["claude_launch_profiles"]
    assert not config.parse_launch_profiles([])
    assert not config.parse_launch_profiles(None)


@pytest.mark.parametrize(
    "entry",
    [
        "noequals",
        "=/bin/true",
        "UPPER=/bin/true",
        "has_underscore=/bin/true",
        f"{'a' * 33}=/bin/true",
        "x=",
        "x=/bin/true --flag",  # arguments
        "x=env FOO=1 /bin/true",  # env + command
        "x=/bin/true;rm",  # still one token — but the next two cover shells and control chars
        "x=/bin/true\nrm",
        "x=/bin/true\x00",
        "x=/bin/true\x1b[0m",
    ],
)
def test_parse_refuses_malformed_entries(entry: str) -> None:
    parsed = config.parse_launch_profiles([entry])
    # ``;`` is not whitespace: one token is all the spec forbids, and resolve() then
    # refuses it because no such file exists. Everything else is dropped at parse time.
    assert parsed in ({}, {"x": "/bin/true;rm"})


def test_parse_accepts_labels_and_one_token() -> None:
    parsed = config.parse_launch_profiles(["a-1=/opt/w/run", "b=wrapper", 7, "c=~/bin/x"])
    assert parsed == {"a-1": "/opt/w/run", "b": "wrapper", "c": "~/bin/x"}


def test_resolve_absolute_path_and_path_name(
    tmp_path: Path, exe: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert config.resolve_launch_profile(LABEL) == str(exe)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    named = _write_exe(bindir / "named-wrap")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    _set_profiles(["viapath=named-wrap"])
    assert config.resolve_launch_profile("viapath") == str(named)


def test_resolve_refuses_unknown_missing_and_non_executable(tmp_path: Path, exe: Path) -> None:
    with pytest.raises(config.LaunchProfileError, match="not configured"):
        config.resolve_launch_profile("nope")
    with pytest.raises(config.LaunchProfileError, match="not a valid label"):
        config.resolve_launch_profile("Bad Label")
    plain = tmp_path / "plain"
    plain.write_text("x", encoding="utf-8")
    _set_profiles([f"plain={plain}", f"gone={tmp_path / 'gone'}", "nowhere=no-such-cmd-xyz"])
    for label in ("plain", "gone", "nowhere"):
        with pytest.raises(config.LaunchProfileError, match="not found or is not executable"):
            config.resolve_launch_profile(label)
    _vanish(exe)  # resolved at launch too: a later deletion refuses
    _set_profiles([f"{LABEL}={exe}"])
    with pytest.raises(config.LaunchProfileError):
        config.resolve_launch_profile(LABEL)


# --------------------------------------------------------------------------- #
# store: column, migration, old reader
# --------------------------------------------------------------------------- #
def test_create_draft_persists_the_profile_and_defaults_to_none(tmp_path: Path) -> None:
    with Store(tmp_path / "c.db") as store:
        assert store.create_draft("a", "/r", "aim", launch_profile=LABEL).launch_profile == LABEL
        assert store.create_draft("b", "/r", "aim").launch_profile is None


def test_launch_profile_column_is_added_to_a_pre_existing_db(tmp_path: Path) -> None:
    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy = store_mod._SCHEMA.replace("    launch_profile    TEXT,\n", "")
    assert "launch_profile" not in legacy
    conn = sqlite3.connect(db)
    conn.executescript(legacy)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('old', '/repo/old')")
    conn.commit()
    conn.close()
    with Store(db) as store:
        old = store.get("old")
        assert old is not None and old.launch_profile is None
        store.update_fields("old", launch_profile=LABEL)
        refreshed = store.get("old")
        assert refreshed is not None and refreshed.launch_profile == LABEL


def test_an_old_reader_drops_the_unknown_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ccc that predates the column still reads a DB a newer ccc migrated."""
    from command_center import store as store_mod

    with Store(tmp_path / "c.db") as store:
        store.create_draft("a", "/r", "aim", launch_profile=LABEL)
    monkeypatch.setattr(
        store_mod,
        "_SESSION_FIELDS",
        frozenset(store_mod._SESSION_FIELDS - {"launch_profile"}),
    )
    with Store(tmp_path / "c.db") as store:
        row = store.get("a")
        assert row is not None and row.session_id == "a" and row.launch_profile is None


# --------------------------------------------------------------------------- #
# env + argv renderings
# --------------------------------------------------------------------------- #
def test_env_exports_only_the_label_and_never_clears_codex() -> None:
    base = {"PATH": "/usr/bin", accounts.PROFILE_VAR: "stale"}
    on = accounts.session_launch_env(Session(session_id="s", launch_profile=LABEL), base)
    assert on[accounts.PROFILE_VAR] == LABEL
    off = accounts.session_launch_env(Session(session_id="s"), base)
    assert accounts.PROFILE_VAR not in off  # an ambient label never leaks into a bare launch
    both = accounts.session_launch_env(
        Session(session_id="s", launch_profile=LABEL, no_codex=True), {}
    )
    assert both["CCC_NO_CODEX"] == "1" and both[accounts.PROFILE_VAR] == LABEL


def test_prefix_and_in_place_renderings(monkeypatch: pytest.MonkeyPatch) -> None:
    on = accounts.session_launch_env_prefix(accounts.LaunchTarget("", False, LABEL))
    assert f"export {accounts.PROFILE_VAR}={LABEL}; " in on
    off = accounts.session_launch_env_prefix(accounts.LaunchTarget("", False))
    assert accounts.PROFILE_VAR not in off  # typed strings of profile-less sessions: unchanged
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    monkeypatch.setenv(accounts.PROFILE_VAR, "stale")
    accounts.session_apply_to_environ(Session(session_id="s"))
    assert accounts.PROFILE_VAR not in os.environ
    accounts.session_apply_to_environ(Session(session_id="s", launch_profile=LABEL))
    assert os.environ[accounts.PROFILE_VAR] == LABEL
    monkeypatch.setenv(accounts.PROFILE_VAR, "stale")
    accounts.pin_environ("", False)
    assert accounts.PROFILE_VAR not in os.environ
    accounts.pin_environ("", False, LABEL)
    assert os.environ[accounts.PROFILE_VAR] == LABEL


def test_argv_swaps_only_the_executable(exe: Path) -> None:
    plain = launch_argv.claude_argv(resume="sid", name="", prompt="p", model="m")
    profiled = launch_argv.claude_argv(
        resume="sid", name="", prompt="p", model="m", launch_profile=LABEL
    )
    assert plain[0] == "claude" and profiled[0] == str(exe)
    assert profiled[1:] == plain[1:]
    assert launch_argv.profile_argv(profiled, LABEL) == profiled  # idempotent
    with pytest.raises(config.LaunchProfileError):
        launch_argv.claude_argv(name="", launch_profile="nope")


def test_command_string_swaps_the_executable_and_exports_the_label(exe: Path) -> None:
    target = accounts.LaunchTarget("", True, LABEL)
    command = launch_argv.claude_command(target, launch_argv.claude_argv(resume="sid", name=""))
    assert f"export {accounts.PROFILE_VAR}={LABEL}; " in command
    assert "export CCC_NO_CODEX=1; " in command
    assert f"{exe} --resume sid" in command and " claude " not in command
    bare = launch_argv.claude_command(
        accounts.LaunchTarget("", False), launch_argv.claude_argv(resume="sid", name="")
    )
    assert "claude --resume sid" in bare


def test_command_string_refuses_an_unresolvable_profile(exe: Path) -> None:
    _vanish(exe)
    with pytest.raises(config.LaunchProfileError):
        launch_argv.claude_command(
            accounts.LaunchTarget("", False, LABEL), launch_argv.claude_argv(name="")
        )


# --------------------------------------------------------------------------- #
# every launch surface × (profile, no_codex)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("no_codex", [False, True])
def test_resume_in_new_tab_carries_the_profile(
    exe: Path, monkeypatch: pytest.MonkeyPatch, no_codex: bool
) -> None:
    """`ccc resume-job` / TUI `r` + undo-close / `ccc jump` all land here."""
    seen = _tabs(monkeypatch)
    assert terminal.resume_in_new_tab("/repo", "sid", "", no_codex=no_codex, launch_profile=LABEL)
    command = seen[0]
    assert f"export {accounts.PROFILE_VAR}={LABEL}; " in command
    assert f"{exe} --resume sid" in command
    assert ("export CCC_NO_CODEX=1; " in command) is no_codex


def test_resume_in_new_tab_refuses_before_trust_or_tab_when_unresolvable(
    exe: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _tabs(monkeypatch)
    monkeypatch.setattr(
        accounts, "ensure_trusted", lambda *_a, **_k: pytest.fail("trust granted on a refusal")
    )
    _vanish(exe)
    assert terminal.resume_in_new_tab("/repo", "sid", "", launch_profile=LABEL) is False
    assert not seen


def test_resume_halted_in_new_tab_refuses_a_profile(
    exe: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _tabs(monkeypatch)
    script = _write_exe(tmp_path / "continue")
    assert not terminal.resume_halted_in_new_tab(
        str(tmp_path), "sid", str(script), "", launch_profile=LABEL
    )
    assert not seen and exe.exists()


def test_halted_auto_resume_refuses_before_the_reap(
    job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile session is never reaped/relaunched by the halted-session watcher."""
    from command_center import resume

    calls: list[str] = []
    monkeypatch.setattr(resume, "_reap_fresh", lambda *_a, **_k: calls.append("reap"))

    def launch(*_a: object, **_k: object) -> bool:
        calls.append("launch")
        return True

    monkeypatch.setattr(resume, "_launch_resume", launch)
    state = resume.QueueState()
    adapter: Any = object()  # never consulted: the refusal comes first
    actions = [
        resume.Action(kind="reap", session_id=job, cwd="/repo"),
        resume.Action(kind="launch_resume", session_id=job, cwd="/repo"),
    ]
    with Store() as store:
        resume.apply_actions(actions, state, store, adapter, config.Config())
    assert not calls


def test_snapshot_restore_carries_and_refuses(exe: Path, tmp_path: Path) -> None:
    pane = snapshot.SnapPane(
        kind="claude", cwd=str(tmp_path), session_id="sid", no_codex=True, launch_profile=LABEL
    )
    action = snapshot._claude_action(pane, lambda *_a: [])
    assert action.command is not None and not action.error
    assert f"export {accounts.PROFILE_VAR}={LABEL}; " in action.command
    assert "export CCC_NO_CODEX=1; " in action.command and f"{exe} --resume sid" in action.command
    _vanish(exe)
    refused = snapshot._claude_action(pane, lambda *_a: [])
    assert refused.error and "claude --resume" not in (refused.command or "")


def test_snapshot_pane_round_trips_the_profile() -> None:
    pane = snapshot.SnapPane(kind="claude", cwd="/r", session_id="sid", launch_profile=LABEL)
    assert snapshot.pane_to_json(pane)["launch_profile"] == LABEL
    assert snapshot.pane_from_json(snapshot.pane_to_json(pane)).launch_profile == LABEL
    plain = snapshot.SnapPane(kind="claude", cwd="/r", session_id="sid")
    assert "launch_profile" not in snapshot.pane_to_json(plain)  # old snapshots byte-identical
    row = snapshot.store_row(Session(session_id="s", launch_profile=LABEL))
    assert row.launch_profile == LABEL


@pytest.mark.parametrize("no_codex", [False, True])
def test_cmd_resume_execs_through_the_profile(
    job: str, exe: Path, monkeypatch: pytest.MonkeyPatch, no_codex: bool
) -> None:
    from command_center import core

    with Store() as store:
        store.update_fields(job, no_codex=no_codex)
    monkeypatch.setattr(core, "resume_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_resume(argparse.Namespace(session_id=job))
    assert "--resume" in seen.argv and seen.argv[0] == str(exe)
    assert seen.env[accounts.PROFILE_VAR] == LABEL
    assert (seen.env.get("CCC_NO_CODEX") == "1") is no_codex


def test_cmd_resume_refuses_a_vanished_profile(
    job: str, exe: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import core

    monkeypatch.setattr(core, "resume_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    _no_exec(monkeypatch)
    _vanish(exe)
    assert cli.cmd_resume(argparse.Namespace(session_id=job)) == 1
    assert "refusing to launch" in capsys.readouterr().err
    assert accounts.PROFILE_VAR not in os.environ


@pytest.mark.parametrize("no_codex", [False, True])
def test_cmd_fire_attached_execs_through_the_profile(
    job: str, exe: Path, monkeypatch: pytest.MonkeyPatch, no_codex: bool
) -> None:
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    with Store() as store:
        store.update_fields(job, no_codex=no_codex)
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_fire_attached(argparse.Namespace(session_id=job))
    assert seen.argv[0] == str(exe) and seen.argv[-2:] == ["--resume", job]  # prompt: stdin
    assert seen.env[accounts.PROFILE_VAR] == LABEL
    assert (seen.env.get("CCC_NO_CODEX") == "1") is no_codex


def test_cmd_fire_attached_refuses_before_the_claim(
    job: str, exe: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_exec(monkeypatch)
    _vanish(exe)
    assert cli.cmd_fire_attached(argparse.Namespace(session_id=job)) == 1
    with Store() as store:
        row = store.get(job)
        assert row is not None and row.prompt == "go" and row.fire_at == 0  # parked, disarmed


@pytest.mark.parametrize("no_codex", [False, True])
def test_cmd_start_job_execs_through_the_profile(
    tmp_path: Path, exe: Path, monkeypatch: pytest.MonkeyPatch, no_codex: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with Store() as store:
        store.create_draft(
            "sj", str(repo), "aim", no_codex=no_codex, launch_profile=LABEL, config_dir=""
        )
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a, **_k: True)  # tp#1512 gate
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id="sj", force=True, auto=False))
    assert seen.argv[0] == str(exe) and "--session-id" in seen.argv
    assert seen.env[accounts.PROFILE_VAR] == LABEL
    assert (seen.env.get("CCC_NO_CODEX") == "1") is no_codex


def test_cmd_start_job_refuses_a_vanished_profile_and_keeps_the_draft(
    tmp_path: Path, exe: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with Store() as store:
        store.create_draft("sj", str(repo), "aim", launch_profile=LABEL, fire_at=123)
    accounts.ensure_trusted("", repo)  # past the tp#1512 trust gate: the profile check trips
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")
    _no_exec(monkeypatch)
    _vanish(exe)
    args = argparse.Namespace(session_id="sj", force=True, auto=True)
    assert cli.cmd_start_job(args) == 1
    assert "refusing to launch" in capsys.readouterr().err
    with Store() as store:  # nothing promoted; the auto-arm is disarmed, the job survives
        row = store.get("sj")
        assert row is not None and row.draft is True and row.fire_at == 0
