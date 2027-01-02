"""CLI handler tests: start dates, done/restore of jobs, accept and usage capture."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest
from clistub import _start_job_exec, _StopExec
from storestub import at_statement, impatient_store

from command_center import cli, config
from command_center.models import now_ms
from command_center.store import Store


def _make_scheduled_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_date: str) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress any detached ccc spawn
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        "job-sched", "/no/such/dir", "Re-enable FileVault", prompt="run it", start_date=start_date
    )
    store.close()


def test_start_job_refuses_before_start_date_non_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr(
        "command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: False})()
    )
    called: list[str] = []
    monkeypatch.setattr("command_center.cli.os.execvp", lambda *_a: called.append("exec"))

    assert cmd_start_job(argparse.Namespace(session_id="job-sched")) == 1
    assert not called  # never launched
    store = Store(tmp_path / "command-center" / "state.db")
    assert store.get("job-sched").draft is True  # type: ignore[union-attr]  # untouched
    store.close()


def test_start_job_force_overrides_start_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, timedelta

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    argv, stdin = _start_job_exec(monkeypatch, session_id="job-sched", force=True)
    assert stdin == "run it" and "run it" not in argv


def test_start_job_tty_yes_launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date, timedelta

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr("command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: True})())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    argv, stdin = _start_job_exec(monkeypatch, session_id="job-sched")
    assert stdin == "run it" and "run it" not in argv


def test_start_job_tty_no_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr("command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: True})())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")  # Enter = No
    monkeypatch.setattr(
        "command_center.cli.os.execvp", lambda *_a: (_ for _ in ()).throw(_StopExec)
    )

    assert cmd_start_job(argparse.Namespace(session_id="job-sched")) == 1
    store = Store(tmp_path / "command-center" / "state.db")
    assert store.get("job-sched").draft is True  # type: ignore[union-attr]
    store.close()


def test_start_job_past_start_date_needs_no_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_scheduled_draft(tmp_path, monkeypatch, "2020-01-01")  # date already reached
    argv, stdin = _start_job_exec(monkeypatch, session_id="job-sched")
    assert stdin == "run it" and "run it" not in argv


# ---- done-job / delete-job / restore-job ------------------------------------
def _seed_filed_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str) -> Path:
    """A draft whose future file exists in the tmp-vault future root; returns the file."""
    from command_center import config as _config
    from command_center import future_files

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress detached ccc spawns
    cfg = _config.load_config()  # conftest points every vault dir at tmp_path
    cfg.future_files = True  # these tests exercise the job-file lifecycle (tp#2266 gate)
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(exist_ok=True)
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.create_draft(sid, str(repo_dir), "Ship the feature", prompt="run it")
        file = (
            Path(cfg.future_dir).expanduser()
            / "other"
            / "repo"
            / future_files.job_filename(sid, "Ship the feature")
        )
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(
            future_files.serialize(
                session_id=sid,
                aim="Ship the feature",
                status="registered",
                repo=str(repo_dir),
                prompt="run it",
                created="2026-07-01",
            ),
            encoding="utf-8",
        )
        rel = str(file.relative_to(Path(cfg.vault_root).expanduser()))
        store.update_fields(sid, future_file=rel)
    return file


_JOB_UUID = "aaaa1111-2222-4333-8444-555566667777"


def test_done_job_promotes_draft_to_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center.cli import cmd_done_job

    file = _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_done_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "marked done" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is False and row.done is True and row.done_at > 0
        assert row.archived is False  # a DONE session, not a cancelled draft
    # The future file left the live scan with a terminal "done" status.
    assert not file.exists()
    archive = Path(_config.load_config().future_dir).expanduser() / "_archive"
    copies = list(archive.glob("*.md"))
    assert len(copies) == 1
    assert 'status: "done"' in copies[0].read_text(encoding="utf-8")


def test_done_job_rejects_non_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_done_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.ensure("live-sess", cwd="/repo")
    assert cmd_done_job(argparse.Namespace(session_id="live-sess", file=None)) == 1
    assert "not a live future job" in capsys.readouterr().err


def test_delete_job_moves_file_to_trash_and_soft_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center import future_files
    from command_center.cli import cmd_delete_job

    file = _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "deleted future job" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is True
        assert (row.future_file or "").startswith("01-llm/ccc-tasks/delete/")
    assert not file.exists()
    trash = list(Path(_config.load_config().delete_dir).expanduser().rglob("*.md"))
    assert len(trash) == 1
    text = trash[0].read_text(encoding="utf-8")
    assert 'status: "deleted"' in text
    assert 'deleted: "' in text
    # Restore button only — the start/done/delete action row is gone.
    assert future_files._RESTORE_JOB_COMMAND_ID in text
    assert future_files._START_JOB_COMMAND_ID not in text


def test_restore_job_stages_deleted_job_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center import future_files
    from command_center.cli import cmd_delete_job, cmd_restore_job

    _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert cmd_restore_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "staged back into FUTURE" in capsys.readouterr().out
    cfg = _config.load_config()
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is False
    assert not list(Path(cfg.delete_dir).expanduser().rglob("*.md"))  # trash emptied
    live = list(Path(cfg.future_dir).expanduser().rglob("*.md"))
    assert len(live) == 1
    text = live[0].read_text(encoding="utf-8")
    assert 'status: "registered"' in text
    assert "`BUTTON[start-job, done-job, delete-job]`" in text
    assert future_files._RESTORE_JOB_COMMAND_ID not in text


def _withdrawn_relay_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str) -> None:
    """A relay successor draft its launcher withdrew, its transfer then FAILED (tp#2449 D2)."""
    from command_center.transfer_store import FAILED, Transfer, new_transfer_id

    _seed_filed_draft(tmp_path, monkeypatch, sid)
    with Store(tmp_path / "command-center" / "state.db") as store:
        transfer = Transfer(
            transfer_id=new_transfer_id(),
            source_session="relay-src",
            target_session=sid,
            target_label="private",
            cwd=str(tmp_path / "repo"),
            source_aim="tp#1 done",
            prompt_sha256="ab" * 32,
        )
        store.create_transfer(transfer, 1_800_000_000_000)
        assert store.withdraw_draft(sid) is True
        store.transition_transfer(
            transfer.transfer_id, FAILED, 1_800_000_000_001, failure="launch: no terminal tab"
        )


def test_restore_job_refuses_a_withdrawn_relay_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: restore-job must not revive a draft its relay withdrew."""
    from command_center.cli import cmd_restore_job

    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_restore_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 1
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_mark_done_undo_leaves_a_withdrawn_relay_draft_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: `mark-done --undo` must not un-archive a draft its relay withdrew."""
    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cli.main(["mark-done", "--session", _JOB_UUID, "--undo"]) == 0
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_archive_undo_refuses_a_withdrawn_relay_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: `archive -u` must not un-archive a draft its relay withdrew either."""
    from command_center.cli import cmd_archive

    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_archive(argparse.Namespace(session_id=_JOB_UUID, undo=True)) == 1
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_restore_job_reregisters_pruned_row_from_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center.cli import cmd_delete_job, cmd_restore_job

    _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    cfg = _config.load_config()
    trash = list(Path(cfg.delete_dir).expanduser().rglob("*.md"))[0]
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.delete(_JOB_UUID)  # the row is gone — only the trashed file remains
    assert cmd_restore_job(argparse.Namespace(session_id=None, file=str(trash))) == 0
    assert "re-registered" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is False
        assert row.aim == "Ship the feature"
    assert not trash.exists()
    assert len(list(Path(cfg.future_dir).expanduser().rglob("*.md"))) == 1


# --- multi-account: statusline usage capture routing ----------------------------


def test_account_from_env_matches_configured_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLAUDE_CONFIG_DIR pointing at a configured account resolves to that label."""
    from command_center import config

    work = (tmp_path / "work").resolve()
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": work},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    assert cli._account_from_env() == "work"


def test_account_from_env_unconfigured_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An env dir matching no configured account → None (caller must skip the write)."""
    from command_center import config

    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "somewhere-else"))
    assert cli._account_from_env() is None


def test_account_from_env_single_account_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No env var + exactly one configured account → that sole label."""
    from command_center import config

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": tmp_path / "priv"})
    assert cli._account_from_env() == "private"


def test_account_from_env_multi_without_env_is_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No env var + several accounts → the FIRST (default) label.

    By accounts.py's invariant the default account runs with CLAUDE_CONFIG_DIR UNSET, so
    an unset env unambiguously IS the default account (no guessing). This is the bug fix:
    before it, a private session under a two-account setup never wrote its usage snapshot.
    """
    from command_center import config

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    assert cli._account_from_env() == "private"


def test_account_from_env_set_unknown_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SET env var matching no configured account still returns None (never guess)."""
    from command_center import config

    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "unknown"))
    assert cli._account_from_env() is None


def _live_rate_limits() -> dict:
    import time

    return {
        "five_hour": {"used_percentage": 27, "resets_at": int(time.time()) + 3600},
        "seven_day": {"used_percentage": 93, "resets_at": int(time.time()) + 7 * 86400},
    }


def test_capture_usage_routes_write_to_env_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The captured snapshot lands on the env-selected account, not the private card."""
    import io
    import json

    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = (tmp_path / "work").resolve()
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": work},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    payload = json.dumps({"session_id": "s1", "rate_limits": _live_rate_limits()})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    data = cli._read_statusline_stdin()
    assert data is not None
    cli._capture_usage_from_payload(data)
    assert usage.read_usage() is None  # NOT the private card
    assert usage.read_usage("work") is not None  # landed on the work account


def test_capture_usage_skips_write_when_account_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unresolvable account skips the write entirely — no card is contaminated."""
    import io
    import json

    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "unconfigured"))
    payload = json.dumps({"session_id": "s1", "rate_limits": _live_rate_limits()})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    data = cli._read_statusline_stdin()
    assert data is not None
    cli._capture_usage_from_payload(data)
    assert usage.read_usage() is None
    assert usage.read_usage("work") is None
    # Nothing was written at all.
    assert not list(config.app_home().glob("usage*.json"))


# ---- restart-tui ------------------------------------------------------------
def test_restart_tui_with_no_running_tui_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import jumpstate
    from command_center.cli import cmd_restart_tui

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    assert jumpstate.get_tui() is None  # no TUI registered

    requested: list[bool] = []
    monkeypatch.setattr(jumpstate, "request_restart", lambda: requested.append(True))

    assert cmd_restart_tui(argparse.Namespace()) == 1
    assert not requested  # never even asked for a restart
    assert "no running ccc TUI" in capsys.readouterr().err


def test_restart_tui_exit_code_unchanged_with_stale_panel_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#70 D8: a stale panel server only adds a hint; the TUI contract (exit 0) holds."""
    import os

    from command_center import jumpstate
    from command_center import panelserver as ps

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CCC_HOME", raising=False)
    (tmp_path / "command-center").mkdir(parents=True)
    ps.write_pidfile(ps.paths(), os.getpid(), "ready", 0)  # alive, stale stamp
    tuis = iter([(111, "w0t0p0:A"), None, (111, "w0t0p0:A")])
    monkeypatch.setattr(jumpstate, "get_tui", lambda: next(tuis, (111, "w0t0p0:A")))
    monkeypatch.setattr(jumpstate, "request_restart", lambda: None)
    monkeypatch.setattr(jumpstate, "peek_restart", lambda: False)
    monkeypatch.setattr(cli, "_RESTART_POLL_SEC", 0.0)

    assert cli.cmd_restart_tui(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "restarted ccc TUI" in out
    assert "panel server is stale — ccc panel-server --restart" in out


# ---- mark-done --close / --quiet -------------------------------------------
def test_mark_done_close_arms_close_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mark-done --close` stamps close_requested_at (> 0) alongside marking done."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    assert cli.main(["mark-done", "--session", "s1", "--close"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is True and got.close_requested_at > 0


def test_mark_done_close_is_noop_under_ccc_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under a headless/SDK entrypoint (CCC_INTERNAL) arming is skipped but mark-done still wins."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    assert cli.main(["mark-done", "--session", "s1", "--close"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is True
    assert got.close_requested_at == 0  # arming no-op'd
    assert "--close ignored" in capsys.readouterr().err


def test_mark_done_undo_clears_armed_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`mark-done --undo` disarms any pending close so a resumed session won't self-close."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", close_requested_at=1_234_567)  # previously armed
    assert cli.main(["mark-done", "--session", "s1", "--undo"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is False and got.close_requested_at == 0


@pytest.mark.parametrize(
    "flag, needle",
    [("--close", "UPDATE sessions SET close_requested_at"), ("--undo", "close_token = ''")],
)
def test_no_turn_end_falls_into_mark_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str, needle: str
) -> None:
    """Done and its arm, undo and its disarm were two commits each. A turn end between the
    two of an undo claimed the close of a session already reopened; one between the other
    two saw a session done but not armed."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    path = config.db_path()
    with Store(path) as store:
        store.ensure("s1", cwd="/repo")
        if flag == "--undo":
            store.update_fields("s1", done=True)
            store.arm_close("s1", now_ms())
    seen: list[tuple[bool, str]] = []

    other = impatient_store(path.parent)

    def turn_end() -> None:
        row = other.get("s1")
        try:
            kind, _claim = other.claim_after_turn("s1", now_ms(), 600_000)
        except sqlite3.OperationalError:
            kind = "locked out"
        seen.append((row is not None and row.done, kind))

    def watched() -> Store:
        store = Store(path)
        at_statement(store, needle, turn_end)
        return store

    monkeypatch.setattr(cli, "Store", watched)
    assert cli.main(["mark-done", "--session", "s1", flag]) == 0
    assert seen == [(flag == "--undo", "locked out")]
    with other:
        row = other.get("s1")
        assert row is not None
        assert (row.done, bool(row.close_requested_at)) == ((flag == "--close"),) * 2


def test_mark_done_close_and_undo_is_argparse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--close` and `--undo` are mutually exclusive — argparse rejects them together."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with pytest.raises(SystemExit):
        cli.main(["mark-done", "--session", "s1", "--close", "--undo"])


def test_mark_done_quiet_produces_no_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`-q` suppresses the human summary — stdout stays empty on success."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert cli.main(["mark-done", "--session", "s1", "-q"]) == 0
    assert capsys.readouterr().out == ""
