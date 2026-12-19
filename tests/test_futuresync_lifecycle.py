"""Future sync.

Missing and renamed files, concurrent runs, migration, sweeps and the launch toggle.
"""

from __future__ import annotations

import fcntl
from dataclasses import dataclass
from pathlib import Path

import pytest
from futuresyncstub import Env, _abs, _import_phone_job, _new_draft, _session, _trust_repo

from command_center import config, futuresync
from command_center.future_files import display_hash, job_filename, parse_job_file


# ---------------------------------------------------------------------------
# deletion grace + rename detection
# ---------------------------------------------------------------------------
def test_missing_file_grace_then_archive(env: Env) -> None:
    sid = _new_draft(env, "Fix the bug")
    futuresync.run_sync(env.store, env.cfg)
    _abs(env, sid).unlink()

    # Within grace: the clock starts, the draft is NOT archived.
    futuresync.run_sync(env.store, env.cfg)
    session = _session(env, sid)
    assert session.future_missing_since > 0 and not session.archived
    assert sid in {s.session_id for s in env.store.list_sessions()}

    # Past grace: archived (row kept, still a draft, just hidden from the lists).
    env.store.update_fields(sid, future_missing_since=1)  # ancient → well past grace
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.archived == [sid]
    archived = _session(env, sid)
    assert archived.archived and archived.draft  # not deleted, not un-drafted
    assert sid not in {s.session_id for s in env.store.list_sessions()}  # off the FUTURE list


def test_rename_detection_updates_future_file_instead_of_archiving(env: Env) -> None:
    sid = _new_draft(env, "Fix the bug")
    futuresync.run_sync(env.store, env.cfg)
    old = _abs(env, sid)
    moved = old.parent / "renamed-by-user.md"
    old.rename(moved)

    futuresync.run_sync(env.store, env.cfg)
    session = _session(env, sid)
    assert not session.archived and session.future_missing_since == 0
    assert session.future_file
    assert futuresync._abs_path(env.cfg, session.future_file) == moved


# ---------------------------------------------------------------------------
# flock singleton
# ---------------------------------------------------------------------------
def test_second_concurrent_run_returns_quietly(env: Env) -> None:
    _new_draft(env, "Fix the bug")
    lock_path = config.app_home() / "future_sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = futuresync.run_sync(env.store, env.cfg)  # another holds the lock
        assert report.total() == 0  # no-op: it did not run
    # Lock released → the same call now does the bootstrap export.
    assert futuresync.run_sync(env.store, env.cfg).total() == 1


# ---------------------------------------------------------------------------
# legacy-name migration (<hash>-<slug>.md → <slug>-<hash>.md)
# ---------------------------------------------------------------------------
def test_legacy_name_migration_renames_and_repoints(env: Env) -> None:
    sid = _new_draft(env, "Fix the widget bug")
    futuresync.run_sync(env.store, env.cfg)  # export → new-format <slug>-<hash>.md
    path = _abs(env, sid)
    assert path.name == job_filename(sid, "Fix the widget bug")

    # Simulate the ~19 live legacy files: an old <hash>-<slug>.md on disk whose slug is a
    # FROZEN one that differs from the current AIM's slug — migration must reuse it verbatim.
    legacy = path.parent / f"{display_hash(sid)}-old-frozen-slug.md"
    path.rename(legacy)
    env.store.update_fields(sid, future_file=futuresync._vault_relpath(env.cfg, legacy))

    report = futuresync.run_sync(env.store, env.cfg)
    migrated = _abs(env, sid)
    assert migrated.name == f"old-frozen-slug-{display_hash(sid)}.md"  # slug frozen, hash moved
    assert migrated.exists() and not legacy.exists()
    assert any("migrated" in d for d in report.details)
    assert parse_job_file(migrated.read_text(encoding="utf-8")).session_id == sid

    # A second pass is a no-op: already new format → no rename, no export.
    mtime = migrated.stat().st_mtime_ns
    report2 = futuresync.run_sync(env.store, env.cfg)
    assert not any("migrated" in d for d in report2.details)
    assert report2.total() == 0
    assert migrated.stat().st_mtime_ns == mtime


# ---------------------------------------------------------------------------
# done-draft sweep (draft=1 AND done=1 AND archived=0 → archive file + row)
# ---------------------------------------------------------------------------
def test_done_draft_sweep_archives_file_and_row(env: Env) -> None:
    sid = _new_draft(env, "Wrap it up")
    futuresync.run_sync(env.store, env.cfg)  # export the live mirror file
    live = _abs(env, sid)
    assert live.exists()

    # Legacy state (the a094…/db00…/cd75… rows): done but never archived.
    env.store.update_fields(sid, done=True)

    report = futuresync.run_sync(env.store, env.cfg)
    assert sid in report.archived
    session = _session(env, sid)  # get() still returns archived rows
    assert session.archived is True

    archived = list((env.future_dir / "_archive").glob("*.md"))
    assert len(archived) == 1
    assert 'status: "archived"' in archived[0].read_text(encoding="utf-8")
    assert not live.exists()  # moved out of the live scan


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_sync_future_help_exits_zero() -> None:
    from command_center.cli import build_parser

    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["sync-future", "--help"])
    assert excinfo.value.code == 0


# ---------------------------------------------------------------------------
# phone-friendly launch toggle (launch: true frontmatter flip)
# ---------------------------------------------------------------------------
def test_launch_toggle_spawns_start_job_and_resets(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    calls: list[str] = []

    def fake_spawn(sid: str) -> bool:
        calls.append(sid)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)
    sid = _new_draft(env, "Launch me from the phone")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export
    path = _abs(env, sid)
    text = path.read_text(encoding="utf-8")
    assert "launch: false" in text  # canonical carries the (off) toggle

    path.write_text(text.replace("launch: false", "launch: true"), encoding="utf-8")
    report = futuresync.run_sync(env.store, env.cfg)

    assert report.launched == [sid]
    assert calls == [sid]
    # Flag consumed: file reset to launch: false BEFORE the spawn, so...
    assert "launch: false" in path.read_text(encoding="utf-8")
    # ...the next pass can never retrigger.
    report2 = futuresync.run_sync(env.store, env.cfg)
    assert not report2.launched and calls == [sid]


def test_launch_toggle_failed_spawn_still_consumes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    monkeypatch.setattr(futuresync, "_spawn_launch", lambda sid: False)
    sid = _new_draft(env, "Spawn will fail")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)
    path.write_text(
        path.read_text(encoding="utf-8").replace("launch: false", "launch: true"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.launched == [sid]
    assert any("FAILED" in d for d in report.details)
    assert "launch: false" in path.read_text(encoding="utf-8")


def test_consume_launch_ignores_non_draft(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_spawn(sid: str) -> bool:
        calls.append(sid)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)
    sid = _new_draft(env, "Already promoted out of draft-hood")
    env.store.update_fields(sid, draft=False)
    report = futuresync.SyncReport()
    futuresync._consume_launch(env.store, env.cfg, sid, report)
    assert not calls and not report.launched
    assert any("ignored" in d for d in report.details)


def test_consume_launch_blocked_by_dependency(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """A launch flip on a job whose dependency is unsatisfied: no spawn + sync-error callout."""
    calls: list[str] = []

    def fake_spawn(sid: str) -> bool:
        calls.append(sid)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)

    parent = _new_draft(env, "Parent job that is not done yet")
    child = _new_draft(env, "Child waits on parent")
    env.store.update_fields(child, depends_on=parent)
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export (both files)

    path = _abs(env, child)
    path.write_text(
        path.read_text(encoding="utf-8").replace("launch: false", "launch: true"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert not calls  # blocked → never spawned
    assert child not in report.launched
    assert "<!-- ccc-sync-error -->" in path.read_text(encoding="utf-8")
    assert "blocked: depends on" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# tp#1528: the launch toggle never trusts a folder (start-job --no-grant)
# ---------------------------------------------------------------------------
def test_spawn_launch_passes_force_and_no_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The toggle's tab runs ``start-job --force --no-grant``: trust is checked, never granted."""
    from command_center import terminal

    seen: list[tuple[str, dict[str, object]]] = []

    def _fake_tab(session_id: str, **kwargs: object) -> bool:
        seen.append((session_id, kwargs))
        return True

    monkeypatch.setattr(terminal, "start_job_in_new_tab", _fake_tab)
    assert futuresync._spawn_launch("job-1") is True
    assert seen == [("job-1", {"force": True, "no_grant": True})]


def test_launch_toggle_on_an_untrusted_imported_job_is_blocked(
    env: Env,  # pylint: disable=redefined-outer-name  # the pytest fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A phone import into a never-trusted folder: no spawn, a callout, nothing trusted."""
    from command_center import accounts

    spawned = _no_spawn(monkeypatch)
    sid = _import_phone_job(env)
    claude_json = Path.home() / ".claude.json"
    before = claude_json.read_text(encoding="utf-8")
    path = _tick_launch(env, sid)

    report = futuresync.run_sync(env.store, env.cfg)

    assert not spawned and not report.launched
    assert f"launch blocked (folder not trusted): {sid}" in report.details
    text = path.read_text(encoding="utf-8")
    assert "launch: false" in text  # the toggle was consumed
    callout = _error_callout(text)
    assert "is not trusted for account" in callout
    assert f"ccc open-job {sid}" in callout
    assert claude_json.read_text(encoding="utf-8") == before
    session = _session(env, sid)
    assert not accounts.is_trusted(session.config_dir, session.cwd, ancestors=True)


def test_start_job_no_grant_refusal_writes_the_callout_to_the_job_file(
    env: Env,  # pylint: disable=redefined-outer-name  # the pytest fixture
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The toggle's tab is unwatched: a ``--no-grant`` refusal also reaches the phone."""
    import argparse

    from command_center import cli

    sid = _new_draft(env, "Moved to an untrusted folder")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export → future_file
    path = _abs(env, sid)
    rc = cli.cmd_start_job(
        argparse.Namespace(session_id=sid, force=True, auto=False, no_grant=True)
    )
    assert rc == 1
    assert "the launch toggle never trusts a folder" in capsys.readouterr().err
    callout = _error_callout(path.read_text(encoding="utf-8"))
    assert "is not trusted for account" in callout and f"ccc open-job {sid}" in callout
    session = _session(env, sid)
    assert session.draft and not session.archived


# ---------------------------------------------------------------------------
# FUTURE-draft credential tripwire (the launch_secret_check key)
# ---------------------------------------------------------------------------
#: A value the fake checker treats as a live credential (never a real secret shape).
DUMMY_VALUE = "DUMMY-LIVE-VALUE-0123456789"


_CHECKER_STUB = """#!/bin/sh
case "$1" in
  -h|--help)
    echo "usage: fake-broker {{ scrub | check }} < document"
    exit 0
    ;;
esac
printf '%s\\n' "$1" >> "{calls}"
document=$(cat)
{verdict}
"""


_VERDICT_CLEAN_OR_LEAK = """case "$document" in
  *{value}*)
    echo "LEAK-VERDICT v1: 1 hit(s)"
    echo "LIVE CREDENTIAL IN OUTPUT: test.key" >&2
    exit 1
    ;;
esac
echo "CLEAN-VERDICT v1"
exit 0"""


_VERDICT_DEGRADED = """echo "secret-broker: unavailable — cannot vouch (exit 3)" >&2
exit 3"""


@dataclass
class Checker:
    """A fake secret-broker client: its path, and the log of the verbs it was asked for."""

    path: Path
    calls_file: Path

    @property
    def calls(self) -> list[str]:
        if not self.calls_file.exists():
            return []
        return self.calls_file.read_text(encoding="utf-8").split()


def _checker(tmp_path: Path, *, degraded: bool = False) -> Checker:
    """Write an executable stub speaking the v1 verdict contract (never a real broker)."""
    calls = tmp_path / "checker-calls.log"
    script = tmp_path / ("checker-degraded.sh" if degraded else "checker.sh")
    verdict = _VERDICT_DEGRADED if degraded else _VERDICT_CLEAN_OR_LEAK.format(value=DUMMY_VALUE)
    script.write_text(_CHECKER_STUB.format(calls=calls, verdict=verdict), encoding="utf-8")
    script.chmod(0o755)
    return Checker(script, calls)


def _arm_tripwire(env: Env, checker: Checker) -> None:
    """Arm the launch check and point it at *checker*."""
    env.cfg.launch_secret_check = True
    env.cfg.mirror_scrub_cmd = f"{checker.path} scrub"


def _tick_launch(env: Env, session_id: str) -> Path:
    """Flip the exported file's launch toggle on, the way a phone edit does."""
    path = _abs(env, session_id)
    path.write_text(
        path.read_text(encoding="utf-8").replace("launch: false", "launch: true"),
        encoding="utf-8",
    )
    return path


def _error_callout(text: str) -> str:
    """The managed error block of a job file ("" when there is none)."""
    start = text.find("<!-- ccc-sync-error -->")
    end = text.find("<!-- /ccc-sync-error -->")
    return "" if start < 0 or end < 0 else text[start : end + len("<!-- /ccc-sync-error -->")]


def _no_spawn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the launch spawn with a recorder; returns the list of spawned ids."""
    calls: list[str] = []

    def fake_spawn(sid: str) -> bool:
        calls.append(sid)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)
    return calls


def test_launch_with_credential_in_prompt_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live credential in the prompt: no spawn, a status: error callout naming the label."""
    spawned = _no_spawn(monkeypatch)
    checker = _checker(tmp_path)
    _arm_tripwire(env, checker)
    sid = _new_draft(env, "Rotate the deploy key", prompt=f"use token {DUMMY_VALUE} to deploy")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export
    path = _tick_launch(env, sid)

    report = futuresync.run_sync(env.store, env.cfg)

    assert not spawned
    assert not report.launched
    assert checker.calls == ["check"]
    text = path.read_text(encoding="utf-8")
    assert 'status: "error"' in text
    callout = _error_callout(text)
    assert "live credential in prompt/AIM (test.key)" in callout
    # The label travels, the VALUE never does (it stays only where the user typed it).
    assert DUMMY_VALUE not in callout
    assert any("launch refused (credential test.key)" in d for d in report.details)


def test_launch_with_degraded_checker_is_refused(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checker that cannot vouch is not a clean verdict: fail closed, no spawn."""
    spawned = _no_spawn(monkeypatch)
    checker = _checker(tmp_path, degraded=True)
    _arm_tripwire(env, checker)
    sid = _new_draft(env, "Harmless job", prompt="nothing secret here")
    futuresync.run_sync(env.store, env.cfg)
    path = _tick_launch(env, sid)

    report = futuresync.run_sync(env.store, env.cfg)

    assert not spawned
    assert not report.launched
    callout = _error_callout(path.read_text(encoding="utf-8"))
    assert "credential scrubber degraded" in callout
    assert any("launch refused (scrubber degraded)" in d for d in report.details)


def test_launch_with_clean_prompt_still_spawns(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean verdict changes nothing: the toggle launches exactly as before."""
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    spawned = _no_spawn(monkeypatch)
    checker = _checker(tmp_path)
    _arm_tripwire(env, checker)
    sid = _new_draft(env, "Launch me from the phone", prompt="just do the work")
    futuresync.run_sync(env.store, env.cfg)
    path = _tick_launch(env, sid)

    report = futuresync.run_sync(env.store, env.cfg)

    assert spawned == [sid]
    assert report.launched == [sid]
    assert checker.calls == ["check"]
    assert "<!-- ccc-sync-error -->" not in path.read_text(encoding="utf-8")


def test_launch_tripwire_disarmed_while_the_key_is_off(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``launch_secret_check`` off (the inert default) → no broker needed."""
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    spawned = _no_spawn(monkeypatch)
    checker = _checker(tmp_path)
    env.cfg.mirror_scrub_cmd = f"{checker.path} scrub"  # the key stays off
    sid = _new_draft(env, "Rotate the deploy key", prompt=f"use token {DUMMY_VALUE} to deploy")
    futuresync.run_sync(env.store, env.cfg)
    _tick_launch(env, sid)

    report = futuresync.run_sync(env.store, env.cfg)

    assert spawned == [sid]
    assert report.launched == [sid]
    assert checker.calls == []  # never even resolved


def test_refused_launch_does_not_retrigger_next_pass(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The toggle was consumed before the refusal, so a refused launch never loops."""
    spawned = _no_spawn(monkeypatch)
    checker = _checker(tmp_path)
    _arm_tripwire(env, checker)
    sid = _new_draft(env, "Rotate the deploy key", prompt=f"use token {DUMMY_VALUE} to deploy")
    futuresync.run_sync(env.store, env.cfg)
    path = _tick_launch(env, sid)
    futuresync.run_sync(env.store, env.cfg)
    assert "launch: false" in path.read_text(encoding="utf-8")

    report2 = futuresync.run_sync(env.store, env.cfg)

    assert not spawned
    assert not report2.launched
    assert checker.calls == ["check"]  # one refusal, not one per pass


# ---------------------------------------------------------------------------
# per-job account (config_dir) round-trip in multi-account mode
# ---------------------------------------------------------------------------
@pytest.fixture(name="accounts_two")
def _accounts_two(env: Env, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Pin two accounts (private = the env's CLAUDE_HOME, work) over the single-account default."""
    private = config.claude_home()
    work = env.git_base.parent / "work"
    work.mkdir(exist_ok=True)
    dirs = {"private": Path(private), "work": work}
    monkeypatch.setattr(config, "claude_config_dirs", lambda: dict(dirs))
    return dirs


def test_file_account_edit_imports_to_config_dir(env: Env, accounts_two: dict[str, Path]) -> None:
    from command_center import accounts

    sid = _new_draft(env, "Ship the thing")  # create_draft stamps the default account
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export
    path = _abs(env, sid)
    # Multi-account export always carries a concrete label — the default account's here.
    assert 'account: "private"' in path.read_text(encoding="utf-8")

    # Edit the file to account: "work" → import updates config_dir to the work dir.
    path.write_text(
        path.read_text(encoding="utf-8").replace('account: "private"', 'account: "work"'),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.imported == [sid]
    assert accounts.same_config_dir(_session(env, sid).config_dir, str(accounts_two["work"]))
    # Canonical rewrite keeps account: "work"; the next pass is a no-op (echo suppression).
    assert 'account: "work"' in path.read_text(encoding="utf-8")
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_file_account_edit_back_to_default(env: Env, accounts_two: dict[str, Path]) -> None:
    from command_center import accounts

    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)
    path.write_text(
        path.read_text(encoding="utf-8").replace('account: "private"', 'account: "work"'),
        encoding="utf-8",
    )
    futuresync.run_sync(env.store, env.cfg)
    assert accounts.same_config_dir(_session(env, sid).config_dir, str(accounts_two["work"]))

    # Edit back to the default label → config_dir returns to claude_home().
    path.write_text(
        path.read_text(encoding="utf-8").replace('account: "work"', 'account: "private"'),
        encoding="utf-8",
    )
    futuresync.run_sync(env.store, env.cfg)
    assert accounts.same_config_dir(_session(env, sid).config_dir, str(config.claude_home()))


@pytest.mark.usefixtures("accounts_two")
def test_default_account_draft_exports_default_label(env: Env) -> None:
    # A DB-side default-account draft always exports a concrete label (never a blank select).
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    assert 'account: "private"' in _abs(env, sid).read_text(encoding="utf-8")
