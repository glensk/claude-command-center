"""Launch profiles: await arms and fires, continue-session and registered drafts."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import continuestub as tcs
import pytest
from bridgestub import SID, World, run_cli
from profilestub import (
    LABEL,
    _Exec,
    _no_exec,
    _resume_in_new_tab_calls,
    _set_profiles,
    _tabs,
    _vanish,
    _write_exe,
)

from command_center import (
    accounts,
    cli,
    continue_session,
    future_files,
    terminal,
)
from command_center.models import Session
from command_center.store import Store

PURPOSE = "Waiting for the requester to confirm the quota."


def _arm_group(job: str, tmp_path: Path, **extra: Any) -> int:
    """Arm a one-source await group on *job* through the store (what ``ccc await`` writes)."""
    from command_center.await_store import SourceSpec

    now = int(time.time())
    with Store() as store:
        return store.arm_await(
            job,
            config_dir=str(tmp_path / "acct"),
            cwd=str(tmp_path),
            no_codex=False,
            prompt_template="Reply arrived: {event}. Continue.",
            until_epoch=now + 3600,
            sources=[SourceSpec(kind="zoho-reply", spec={}, watermark="w")],
            now=now,
            purpose=PURPOSE,
            items=[],
            **extra,
        )


def _deliver(gid: int) -> str:
    """Fire *gid* and mark it ``delivering``; returns the delivery token."""
    now = int(time.time())
    with Store() as store:
        src = store.lease_due_sources(now + 120)[0][0]
        token = store.fire_group(
            gid,
            src.id,
            src.lease_token,
            event_id="e:1",
            payload="{}",
            remote_epoch=now,
            watermark="w2",
            now=now,
        )
        assert token and store.mark_delivering(gid, token, now)
    return token


@pytest.mark.parametrize("fresh", [True, False])
def test_await_arm_carries_the_profile_name(
    job: str, fresh: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc await`` (-F or resume) snapshots the profile NAME onto the group, not the exe."""
    from command_center import await_cli

    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a: True)

    parser = cli.build_parser(only="await")
    argv = ["await", "-s", job, "-x", "true", "-u", "1d", "-m", "{event}", "-P", PURPOSE]
    args = parser.parse_args(argv + (["-F"] if fresh else []))
    assert await_cli.cmd_await(args) == 0
    with Store() as store:
        group = store.get_await_group(1)
        assert group is not None and group.launch_profile == LABEL and group.fresh is fresh


def test_await_arm_without_a_profile_stores_none(tmp_path: Path, exe: Path) -> None:
    del exe
    with Store() as store:
        store.ensure("plain", cwd=str(tmp_path))
    gid = _arm_group("plain", tmp_path)
    with Store() as store:
        group = store.get_await_group(gid)
        assert group is not None and group.launch_profile == ""


def test_await_arm_refuses_an_unresolvable_profile(
    job: str, exe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import await_cli

    _vanish(exe)
    parser = cli.build_parser(only="await")
    args = parser.parse_args(
        ["await", "-s", job, "-F", "-x", "true", "-u", "1d", "-m", "{event}", "-P", PURPOSE]
    )
    assert await_cli.cmd_await(args) != 0
    assert "launch profile" in capsys.readouterr().err
    with Store() as store:
        assert store.get_await_group(1) is None


def test_await_group_columns_are_added_to_a_pre_existing_db(tmp_path: Path) -> None:
    """An older DB (no ``await_groups.launch_profile`` / ``transfers.launch_profile``) migrates."""
    db = tmp_path / "old.db"
    with Store(db) as store:
        store.ensure("s", cwd=str(tmp_path))
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE await_groups DROP COLUMN launch_profile")
    conn.execute("ALTER TABLE transfers DROP COLUMN launch_profile")
    conn.execute("INSERT INTO transfers (transfer_id, source_session) VALUES ('told', 's')")
    conn.commit()
    conn.close()
    with Store(db) as store:
        old = store.get_transfer("told")
        assert old is not None and old.launch_profile == ""
        cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(await_groups)")}
        assert "launch_profile" in cols


def test_fire_await_fresh_execs_through_the_profile(
    job: str, exe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivery re-resolves the NAME: the new session starts through the executable."""
    gid = _arm_group(job, tmp_path, fresh=True, launch_profile=LABEL)
    token = _deliver(gid)
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a: True)
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_fire_await(argparse.Namespace(group_id=gid, token=token))
    assert seen.argv[0] == str(exe) and "--resume" not in seen.argv
    assert seen.env[accounts.PROFILE_VAR] == LABEL


def test_fire_await_refuses_a_vanished_profile(
    job: str, exe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile that stopped resolving blocks the delivery; nothing execs, nothing claimed."""
    gid = _arm_group(job, tmp_path, fresh=True, launch_profile=LABEL)
    token = _deliver(gid)
    _vanish(exe)
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a: True)
    _no_exec(monkeypatch)
    assert cli.cmd_fire_await(argparse.Namespace(group_id=gid, token=token)) == 1
    with Store() as store:
        group = store.get_await_group(gid)
        assert group is not None and group.state == "blocked"


def test_fire_await_old_group_falls_back_to_the_session_profile(
    job: str, exe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group armed before the column existed still delivers through the session's profile."""
    gid = _arm_group(job, tmp_path)  # launch_profile "" (as a migrated old row reads)
    token = _deliver(gid)
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a: True)
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_fire_await(argparse.Namespace(group_id=gid, token=token))
    assert seen.argv[0] == str(exe) and "--resume" in seen.argv


# --------------------------------------------------------------------------- #
# continue-session: the profile travels state -> transfer -> draft -> accept
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("exe")
def test_continue_session_state_reports_the_profile(
    harness: tcs._Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    del harness
    with Store() as store:
        store.update_fields(tcs.SID, launch_profile=LABEL)
    assert cli.main(["continue-session", "state", "-s", tcs.SID, "-j"]) == 0
    assert json.loads(capsys.readouterr().out)["launch_profile"] == LABEL


@pytest.mark.usefixtures("exe")
def test_continue_session_start_carries_the_profile_end_to_end(harness: tcs._Harness) -> None:
    with Store() as store:
        store.update_fields(tcs.SID, launch_profile=LABEL)
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(tcs.SID)
        assert transfer.launch_profile == LABEL and transfer.state == "finalized"
        draft = store.get(transfer.target_session)
        assert draft is not None and draft.launch_profile == LABEL
        assert "launch_profile" in transfer.to_dict()


@pytest.mark.usefixtures("exe")
def test_continue_session_without_a_profile_stays_bare(harness: tcs._Harness) -> None:
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(tcs.SID)
        assert transfer.launch_profile == ""
        draft = store.get(transfer.target_session)
        assert draft is not None and draft.launch_profile is None


def test_continue_session_start_refuses_an_unresolvable_profile(
    exe: Path, harness: tcs._Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fail closed: no transfer, no draft, no tab; the source stays authoritative."""
    with Store() as store:
        store.update_fields(tcs.SID, launch_profile=LABEL)
    _vanish(exe)
    assert harness.start() == 1
    assert "authoritative" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(tcs.SID) == []
        source = store.get(tcs.SID)
        assert source is not None and not source.handed_off_to


def test_continue_session_retry_re_resolves_the_profile(exe: Path, harness: tcs._Harness) -> None:
    """A profile that vanishes between a timed-out start and its retry refuses the retry."""
    with Store() as store:
        store.update_fields(tcs.SID, launch_profile=LABEL)
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    _vanish(exe)
    assert harness.start("-w", "0") == 1
    assert len(harness.launches) == 1  # the retry never relaunched
    with Store() as store:
        (transfer,) = store.transfers_of(tcs.SID)
        assert transfer.state == "opened"


# --------------------------------------------------------------------------- #
# SessionStart adopts the shell's profile (tp#2303: a session started outside ccc)
# --------------------------------------------------------------------------- #
def _session_start(monkeypatch: pytest.MonkeyPatch, sid: str, label: str) -> None:
    from command_center import hooks

    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    monkeypatch.setenv(accounts.PROFILE_VAR, label)
    assert hooks.handle_session_start({"session_id": sid, "cwd": "/repo"}) == 0
    monkeypatch.delenv(accounts.PROFILE_VAR)


@pytest.mark.usefixtures("exe")
def test_session_start_records_a_configured_env_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session_start(monkeypatch, "fresh", LABEL)
    with Store() as store:
        row = store.get("fresh")
        assert row is not None and row.launch_profile == LABEL


@pytest.mark.usefixtures("exe")
def test_session_start_ignores_an_unconfigured_env_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session_start(monkeypatch, "fresh", "apinope")
    with Store() as store:
        row = store.get("fresh")
        assert row is not None and row.launch_profile is None


def test_session_start_never_replaces_a_recorded_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    _set_profiles(
        [f"{LABEL}={_write_exe(tmp_path / 'a')}", f"apipriv={_write_exe(tmp_path / 'b')}"]
    )
    with Store() as store:
        store.ensure("kept", cwd="/repo")
        store.update_fields("kept", launch_profile="apipriv")
    _session_start(monkeypatch, "kept", LABEL)
    with Store() as store:
        row = store.get("kept")
        assert row is not None and row.launch_profile == "apipriv"


def test_env_profile_session_relays_to_a_successor_on_the_same_profile(
    exe: Path, harness: tcs._Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """capiw end to end: SessionStart records the label, continue-session carries it, and
    the successor's ``start-job`` execs the profile's executable with the label exported."""
    _session_start(monkeypatch, tcs.SID, LABEL)
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(tcs.SID)
        assert transfer.launch_profile == LABEL
        target = transfer.target_session
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")
    monkeypatch.setattr(accounts, "is_trusted", lambda *_a, **_k: True)  # tp#1512 gate
    seen = _Exec()
    monkeypatch.setattr(os, "execvp", seen)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=target, force=True, auto=False))
    assert seen.argv[0] == str(exe) and target in seen.argv
    assert seen.env[accounts.PROFILE_VAR] == LABEL


def test_old_transfer_rows_read_as_no_profile() -> None:
    with Store() as store:
        store.conn.execute("INSERT INTO transfers (transfer_id, source_session) VALUES ('t', 'x')")
        store.conn.commit()
        row = store.get_transfer("t")
        assert row is not None and row.launch_profile == ""


def test_switch_account_and_switch_now_refuse_a_profile(
    job: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import spawn

    monkeypatch.setattr(spawn, "spawn_ccc", lambda *_a, **_k: pytest.fail("spawned a relauncher"))
    args = argparse.Namespace(
        session=job,
        config_dir=str(Path("/tmp/other")),
        source_dir="/tmp/src",
        cwd="/repo",
        prompt="",
        iterm="",
        tmux_pane="",
        pid=0,
        force=False,
        no_codex=False,
        auto=False,
    )
    assert cli.cmd_switch_now(args) == 1
    assert "launch profile" in capsys.readouterr().err


def test_limitswitch_declines_a_profile_session(job: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import limitswitch
    from command_center.models import LiveSession

    live = LiveSession(
        pid=1, session_id=job, cwd="/repo", kind="interactive", alive=True, config_dir="/cfg/x"
    )

    class _Adapter:
        def discover(self) -> list[LiveSession]:
            return [live]

    monkeypatch.setattr(limitswitch, "ClaudeAdapter", _Adapter)
    monkeypatch.setattr(
        limitswitch, "observe", lambda *_a, **_k: pytest.fail("a profile session was observed")
    )
    switched, detail = limitswitch._run(job)  # noqa: SLF001
    assert switched is False and "launch profile" in detail


def test_row_helper_forwards_every_launch_field(exe: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TUI ``r`` / undo-close / jump / resume-job go through the row helper."""
    seen = _tabs(monkeypatch)
    row = Session(session_id="sid", cwd="/repo", config_dir="", no_codex=True, launch_profile=LABEL)
    assert terminal.resume_session_in_new_tab(row)
    assert (
        f"export {accounts.PROFILE_VAR}={LABEL}; " in seen[0] and f"{exe} --resume sid" in seen[0]
    )
    assert "export CCC_NO_CODEX=1; " in seen[0]


def test_no_resume_in_new_tab_caller_drops_the_profile() -> None:
    """Static guard: each direct ``resume_in_new_tab`` caller forwards the session's profile."""
    missing: list[str] = []
    for rel, call in _resume_in_new_tab_calls():
        head = call[: call.index("):") + 2] if "):" in call else call[:300]
        if "launch_profile" not in head and "no_codex" in head:
            missing.append(f"{rel}: resume_in_new_tab({head}")
    assert not missing, "resume surfaces dropping the profile:\n" + "\n".join(missing)


def test_no_exec_surface_builds_a_bare_argv_for_a_session_row() -> None:
    """Static guard: every in-place exec built off a session row passes its profile."""
    text = (Path(cli.__file__)).read_text(encoding="utf-8")
    assert text.count("_profile_argv(") >= 3  # resume, fire-attached (+ the helper itself)
    assert "launch_profile=profile" in text  # start-job's argv


# --------------------------------------------------------------------------- #
# CLI: new-job -L, identity, machine contracts
# --------------------------------------------------------------------------- #
def _new_job(repo: Path, *extra: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["new-job", "-a", "do x", "-c", str(repo), *extra])


def test_new_job_registers_the_profile_and_json_reports_it(
    tmp_path: Path, exe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exe.exists()
    assert cli.cmd_new_job(_new_job(tmp_path, "-L", LABEL, "-J")) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["launch_profile"] == LABEL
    with Store() as store:
        row = store.get(doc["session_id"])
        assert row is not None and row.launch_profile == LABEL
    assert cli.cmd_new_job(_new_job(tmp_path, "-J")) == 0
    assert json.loads(capsys.readouterr().out)["launch_profile"] == ""


def test_new_job_refuses_unknown_and_unresolvable_labels(
    tmp_path: Path, exe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.cmd_new_job(_new_job(tmp_path, "-L", "bogus")) == 1
    assert "not configured" in capsys.readouterr().err
    _vanish(exe)
    assert cli.cmd_new_job(_new_job(tmp_path, "-L", LABEL)) == 1
    assert "not found or is not executable" in capsys.readouterr().err
    with Store() as store:
        assert [s for s in store.list_sessions() if s.draft] == []  # no row was created


def test_idempotency_key_conflicts_on_a_different_profile(
    tmp_path: Path, exe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exe.exists()
    assert cli.cmd_new_job(_new_job(tmp_path, "-K", "k", "-L", LABEL, "-J")) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.cmd_new_job(_new_job(tmp_path, "-K", "k", "-L", LABEL, "-J")) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["created"] is False and again["session_id"] == first["session_id"]
    assert cli.cmd_new_job(_new_job(tmp_path, "-K", "k", "-J")) == 2  # profile dropped
    assert "launch_profile" in capsys.readouterr().err
    other = tmp_path / "other"
    other.mkdir()
    assert cli.cmd_new_job(_new_job(other, "-K", "k2", "-J")) == 0
    capsys.readouterr()
    assert cli.cmd_new_job(_new_job(other, "-K", "k2", "-L", LABEL, "-J")) == 2
    assert "launch_profile" in capsys.readouterr().err


def test_idempotency_claim_stores_the_profile_for_a_racing_loser(tmp_path: Path) -> None:
    with Store(tmp_path / "c.db") as store:
        sid, created = store.claim_idempotency_key("k", "s1", "/r", launch_profile=LABEL)
        row = store.get(sid)
        assert created and row is not None and row.launch_profile == LABEL


def test_jobs_listing_json_and_tag(
    tmp_path: Path, exe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exe.exists()
    with Store() as store:
        store.create_draft("p1", str(tmp_path), "profiled", launch_profile=LABEL)
        store.create_draft("n1", str(tmp_path), "normal")
    cli.cmd_jobs(argparse.Namespace(json=True))
    jobs = {j["session_id"]: j for j in json.loads(capsys.readouterr().out)["jobs"]}
    assert jobs["p1"]["launch_profile"] == LABEL and jobs["n1"]["launch_profile"] is None
    cli.cmd_jobs(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    assert any(f"[profile: {LABEL}]" in line for line in lines if "profiled" in line)
    assert all("[profile:" not in line for line in lines if "normal" in line)


def test_sessions_json_reports_the_profile(tmp_path: Path) -> None:
    from command_center import bridge_cli
    from command_center.models import LiveSession

    live = LiveSession(
        pid=1, session_id="s1", cwd="/r", kind="interactive", raw_status="idle", alive=True
    )
    with Store(tmp_path / "c.db") as store:
        store.ensure("s1", cwd="/r")
        store.update_fields("s1", launch_profile=LABEL)
        row = store.get("s1")
    entry = bridge_cli.session_entry(live, row, (None, False), lambda cd: cd)
    assert entry["launch_profile"] == LABEL
    assert (
        bridge_cli.session_entry(live, None, (None, False), lambda cd: cd)["launch_profile"] is None
    )


def test_inspect_json_reports_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bridgestub import assistant, turn_end, user

    world = World(tmp_path)
    world.write(user("work"), *turn_end("done"))
    code, env, _err = run_cli(monkeypatch, capsys, world, ["inspect", "-s", SID, "-N", "-j"])
    assert code == 0 and env is not None and env["data"]["launch_profile"] is None
    with Store(world.db) as store:
        store.update_fields(SID, launch_profile=LABEL)
    code, env, _err = run_cli(monkeypatch, capsys, world, ["inspect", "-s", SID, "-N", "-j"])
    assert code == 0 and env is not None and env["data"]["launch_profile"] == LABEL
    assert assistant is not None


# --------------------------------------------------------------------------- #
# future-job files carry it (the store stays the authority)
# --------------------------------------------------------------------------- #
def test_job_file_round_trips_the_profile_and_stays_byte_stable_when_unset() -> None:
    sid = "11111111-1111-4111-8111-111111111111"
    plain = future_files.serialize(session_id=sid, aim="a")
    assert "launch_profile" not in plain
    assert future_files.parse_job_file(plain).launch_profile == ""
    flagged = future_files.serialize(session_id=sid, aim="a", launch_profile=LABEL)
    assert f'launch_profile: "{LABEL}"' in flagged
    parsed = future_files.parse_job_file(flagged)
    assert parsed.launch_profile == LABEL
    assert (
        future_files.serialize(session_id=sid, aim="a", launch_profile=parsed.launch_profile)
        == flagged
    )


def test_job_file_validation_requires_a_resolvable_profile(tmp_path: Path, exe: Path) -> None:
    repo = tmp_path / "cat" / "repo"
    repo.mkdir(parents=True)
    sid = "11111111-1111-4111-8111-111111111111"

    def errors(label: str) -> list[str]:
        job = future_files.parse_job_file(
            future_files.serialize(session_id=sid, aim="x", repo="cat/repo", launch_profile=label)
        )
        return future_files.validate(job, tmp_path)

    assert not [e for e in errors(LABEL) if "launch profile" in e]
    assert any("launch profile" in e for e in errors("bogus"))
    _vanish(exe)
    assert any("launch profile" in e for e in errors(LABEL))


def test_registered_draft_serializes_its_stored_profile(tmp_path: Path) -> None:
    """The canonical file text comes from the row, so a hand edit never re-routes billing."""
    from command_center import futuresync

    with Store(tmp_path / "c.db") as store:
        row = store.create_draft("d1", "/r", "aim", launch_profile=LABEL)
    text = futuresync._serialize_registered(  # noqa: SLF001
        row, "cat/repo", [], created="2026-10-29", status="ready"
    )
    assert future_files.parse_job_file(text).launch_profile == LABEL
