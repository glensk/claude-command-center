"""Tests for the two-sided FUTURE-job ↔ Obsidian file reconciler (:mod:`futuresync`).

Hermetic: a tmp ``CLAUDE_HOME`` (store + flock + sidecar), a tmp ``$GIT_BASE`` and a tmp
vault. No Obsidian, no real ``ccc`` spawns (``CCC_INTERNAL`` + scoring/short-aim off).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from futuresyncstub import Env, _abs, _import_phone_job, _new_draft, _session, _trust_repo

from command_center import futuresync
from command_center.future_files import job_filename, parse_job_file, serialize


# ---------------------------------------------------------------------------
# bootstrap + echo suppression
# ---------------------------------------------------------------------------
def test_bootstrap_export_and_echo_suppression(env: Env) -> None:
    sid = _new_draft(env, "Fix the widget bug")
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.exported == [sid]

    path = _abs(env, sid)
    assert path.exists()
    assert path.name == job_filename(sid, "Fix the widget bug")
    assert path.parent == env.future_dir / "home" / "ccc"
    session = _session(env, sid)
    assert session.future_sync_hash and session.future_synced_at > 0
    assert 'status: "registered"' in path.read_text(encoding="utf-8")

    # A second pass with no change must write NOTHING (kills the launchd retrigger loop).
    mtime = path.stat().st_mtime_ns
    report2 = futuresync.run_sync(env.store, env.cfg)
    assert report2.total() == 0
    assert path.stat().st_mtime_ns == mtime


def test_bootstrap_cwd_outside_git_base_lands_under_other(env: Env, tmp_path: Path) -> None:
    external = tmp_path / "external-repo"
    external.mkdir()
    sid = str(uuid.uuid4())
    env.store.create_draft(sid, str(external), "Do external work")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)
    assert path.parent == env.future_dir / "other" / "external-repo"
    assert path.exists()


# ---------------------------------------------------------------------------
# import (file wins)
# ---------------------------------------------------------------------------
def test_file_edit_imports_via_set_aim_and_rewrites_canonical(env: Env) -> None:
    sid = _new_draft(env, "Fix the widget bug")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)

    path.write_text(
        path.read_text(encoding="utf-8").replace("Fix the widget bug", "Fix the login bug"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert report.imported == [sid]
    assert _session(env, sid).aim == "Fix the login bug"
    # set_aim chokepoint recorded history: original + the imported edit.
    history = env.store.list_aim_history(sid)
    assert [r.aim for r in history] == ["Fix the widget bug", "Fix the login bug"]
    # Canonical rewrite keeps status registered; the new hash makes the next pass a no-op.
    assert 'status: "registered"' in path.read_text(encoding="utf-8")
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_concurrent_db_and_file_edit_file_wins_and_conflict_recorded(env: Env) -> None:
    sid = _new_draft(env, "Original aim")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)

    # DB also changed (agent set the AIM), and the last sync is ancient → a real conflict.
    env.store.set_aim(sid, "DB-side aim")
    env.store.update_fields(sid, future_synced_at=1)
    path.write_text(
        serialize(session_id=sid, aim="File wins aim", status="registered", repo="home/ccc"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert _session(env, sid).aim == "File wins aim"  # file wins
    assert any("conflict" in d for d in report.details)
    assert futuresync._CN_START in _abs(env, sid).read_text(encoding="utf-8")
    # The conflict note is a fixed point: the next no-op pass preserves it, writing nothing.
    mtime = _abs(env, sid).stat().st_mtime_ns
    assert futuresync.run_sync(env.store, env.cfg).total() == 0
    assert _abs(env, sid).stat().st_mtime_ns == mtime


def test_depends_on_file_edit_imports_and_exports(env: Env) -> None:
    parent = _new_draft(env, "Parent job")
    child = _new_draft(env, "Child job")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export of both

    child_path = _abs(env, child)
    text = child_path.read_text(encoding="utf-8")
    assert "depends_on:" not in text  # none yet → key absent (byte-stable)
    # Add the dependency in the file (after the created: line) → import picks it up.
    text = text.replace('status: "registered"', f'status: "registered"\ndepends_on: "{parent}"')
    child_path.write_text(text, encoding="utf-8")
    report = futuresync.run_sync(env.store, env.cfg)

    assert child in report.imported
    assert _session(env, child).depends_on == parent
    # Canonical rewrite keeps depends_on; the next pass is a no-op (echo suppression).
    assert f'depends_on: "{parent}"' in child_path.read_text(encoding="utf-8")
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_depends_on_cycle_import_rejected_with_callout(env: Env) -> None:
    parent = _new_draft(env, "Parent job")
    child = _new_draft(env, "Child job")
    env.store.update_fields(parent, depends_on=child)  # parent already depends on child
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export

    # Editing the child to depend on the parent would close the cycle → rejected.
    child_path = _abs(env, child)
    text = child_path.read_text(encoding="utf-8").replace(
        'status: "registered"', f'status: "registered"\ndepends_on: "{parent}"'
    )
    child_path.write_text(text, encoding="utf-8")
    futuresync.run_sync(env.store, env.cfg)

    assert _session(env, child).depends_on is None  # field NOT imported
    on_disk = child_path.read_text(encoding="utf-8")
    assert "<!-- ccc-sync-error -->" in on_disk
    assert "cycle" in on_disk


def test_llm_models_export_and_import(env: Env) -> None:
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export
    path = _abs(env, sid)

    # Export: the bootstrapped file carries the opus-5.5 defaults.
    text = path.read_text(encoding="utf-8")
    assert 'llm_overseer: "opus-5.5"' in text and 'llm_exec: "opus-5.5"' in text

    # Import (file wins): editing llm_exec in the file lands in the DB.
    path.write_text(text.replace('llm_exec: "opus-5.5"', 'llm_exec: "sonnet-5"'), encoding="utf-8")
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.imported == [sid]
    assert _session(env, sid).llm_exec == "sonnet-5"
    assert _session(env, sid).llm_overseer == "opus-5.5"
    # Canonical rewrite makes the next pass a no-op (echo suppression).
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_db_model_edit_exports_to_file_frontmatter(env: Env) -> None:
    """A DB-side llm_overseer/llm_exec change (as the TUI details pane makes) reaches the file."""
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export (opus-5.5 defaults)
    path = _abs(env, sid)
    assert 'llm_overseer: "opus-5.5"' in path.read_text(encoding="utf-8")

    # Mirror the details-pane save: store.update_fields bumps updated_at → next sync re-exports.
    env.store.update_fields(sid, llm_overseer="opus-4.8", llm_exec="sonnet-5")
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.exported == [sid]
    text = path.read_text(encoding="utf-8")
    assert 'llm_overseer: "opus-4.8"' in text
    assert 'llm_exec: "sonnet-5"' in text
    # Echo suppression: the canonical rewrite makes the next pass a no-op.
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_a_raw_model_id_survives_export_and_import(
    env: Env,  # pylint: disable=redefined-outer-name  # the pytest fixture
) -> None:
    """tp#2335: a job holding a raw model id keeps it across vault syncs, error-free."""
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)  # bootstrap export
    env.store.update_fields(sid, llm_overseer="claude-brand-new-9", llm_exec="claude-brand-new-9")
    assert futuresync.run_sync(env.store, env.cfg).exported == [sid]
    path = _abs(env, sid)
    text = path.read_text(encoding="utf-8")
    assert 'llm_overseer: "claude-brand-new-9"' in text and "<!-- ccc-sync-error -->" not in text
    # A file-side edit to another raw id imports as-is (no fallback to the default).
    path.write_text(
        text.replace('llm_exec: "claude-brand-new-9"', 'llm_exec: "nova-12.5-preview"'),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.imported == [sid]
    assert _session(env, sid).llm_overseer == "claude-brand-new-9"
    assert _session(env, sid).llm_exec == "nova-12.5-preview"
    assert "<!-- ccc-sync-error -->" not in path.read_text(encoding="utf-8")
    assert futuresync.run_sync(env.store, env.cfg).total() == 0


def test_retired_model_in_file_imports_as_replacement(env: Env) -> None:
    """tp#2036: a vault file holding the retired ``opus-5`` syncs, stored as ``opus-5.5``."""
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    env.store.update_fields(sid, llm_overseer="opus-4.8", llm_exec="opus-4.8")
    futuresync.run_sync(env.store, env.cfg)
    path = _abs(env, sid)
    text = path.read_text(encoding="utf-8")
    text = text.replace('llm_overseer: "opus-4.8"', 'llm_overseer: "opus-5"')
    text = text.replace('llm_exec: "opus-4.8"', 'llm_exec: "opus-5"')
    path.write_text(text, encoding="utf-8")
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.imported == [sid]
    assert _session(env, sid).llm_overseer == "opus-5.5"
    assert _session(env, sid).llm_exec == "opus-5.5"
    assert "<!-- ccc-sync-error -->" not in path.read_text(encoding="utf-8")


def test_edit_job_with_retired_model_stores_replacement(env: Env) -> None:
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    env.store.update_fields(sid, llm_overseer="opus-4.8", llm_exec="opus-4.8")
    job = parse_job_file(_abs(env, sid).read_text(encoding="utf-8"))
    job = replace(job, llm_overseer="opus-5", llm_exec="opus-5")
    futuresync.apply_job_fields(env.store, env.cfg, _session(env, sid), job, env.git_base)
    assert _session(env, sid).llm_overseer == "opus-5.5"
    assert _session(env, sid).llm_exec == "opus-5.5"


def test_repo_change_moves_file_and_updates_cwd(env: Env) -> None:
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    old = _abs(env, sid)

    old.write_text(
        serialize(session_id=sid, aim="Ship the thing", status="registered", repo="sdsc/zoho"),
        encoding="utf-8",
    )
    futuresync.run_sync(env.store, env.cfg)

    assert _session(env, sid).cwd == str(env.git_base / "sdsc" / "zoho")
    new = _abs(env, sid)
    assert new.parent == env.future_dir / "sdsc" / "zoho"
    assert new.name == old.name  # slug frozen; only the directory moved
    assert new.exists() and not old.exists()


# ---------------------------------------------------------------------------
# scan exclusions
# ---------------------------------------------------------------------------
def test_archive_dashboard_and_dotdirs_are_ignored(env: Env) -> None:
    ready = serialize(
        session_id=str(uuid.uuid4()), aim="Should not register", status="ready", repo="home/ccc"
    )
    (env.future_dir / "_archive").mkdir()
    (env.future_dir / "_archive" / "old.md").write_text(ready, encoding="utf-8")
    (env.future_dir / "_dashboard.md").write_text("# dashboard\n", encoding="utf-8")
    (env.future_dir / ".hidden.md").write_text(ready, encoding="utf-8")
    hidden_dir = env.future_dir / "home" / "ccc" / ".templates"
    hidden_dir.mkdir(parents=True)
    (hidden_dir / "tpl.md").write_text(ready, encoding="utf-8")

    report = futuresync.run_sync(env.store, env.cfg)
    assert report.registered == []
    assert [s for s in env.store.list_sessions() if s.draft] == []


# ---------------------------------------------------------------------------
# registration of ready files
# ---------------------------------------------------------------------------
def test_unknown_ready_file_registers_and_is_renamed_canonical(env: Env) -> None:
    sid = str(uuid.uuid4())
    manual = env.future_dir / "home" / "ccc" / "manual.md"
    manual.parent.mkdir(parents=True, exist_ok=True)
    manual.write_text(
        serialize(session_id=sid, aim="Do the manual thing", status="ready", repo="home/ccc"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert report.registered == [sid]
    session = _session(env, sid)
    assert session.draft
    canonical = env.future_dir / "home" / "ccc" / job_filename(sid, "Do the manual thing")
    assert canonical.exists() and not manual.exists()
    assert 'status: "registered"' in canonical.read_text(encoding="utf-8")


def test_imported_auto_job_in_an_untrusted_folder_is_disarmed_not_trusted(
    env: Env,  # pylint: disable=redefined-outer-name  # the pytest fixture
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#1512: a futuresync import never grants trust; its --auto launch only checks."""
    import argparse

    from command_center import accounts, cli

    sid = _import_phone_job(env)
    session = _session(env, sid)
    assert not accounts.is_trusted(session.config_dir, session.cwd)  # the import granted nothing
    assert "trusted" not in capsys.readouterr().err
    env.store.update_fields(sid, fire_at=1234)
    rc = cli.cmd_start_job(argparse.Namespace(session_id=sid, force=False, auto=True))
    assert rc == 1
    assert "not trusted" in capsys.readouterr().err
    session = _session(env, sid)
    assert session.draft and session.fire_at == 0  # disarmed, kept as a draft
    assert not accounts.is_trusted(session.config_dir, session.cwd, ancestors=True)


def test_invalid_ready_file_writes_error_once_then_no_op(env: Env) -> None:
    sid = str(uuid.uuid4())
    bad = env.future_dir / "home" / "ccc" / "bad.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        serialize(session_id=sid, aim="x", status="ready", repo="home/does-not-exist"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.errors and env.store.get(sid) is None  # no DB row for an invalid job
    text = bad.read_text(encoding="utf-8")
    assert "> [!error]" in text and 'status: "error"' in text

    mtime = bad.stat().st_mtime_ns
    futuresync.run_sync(env.store, env.cfg)
    assert bad.stat().st_mtime_ns == mtime  # idempotent — no retrigger loop
    assert env.store.get(sid) is None


# ---------------------------------------------------------------------------
# duplicates
# ---------------------------------------------------------------------------
def test_duplicate_uuid_copy_gets_fresh_uuid_and_registers(env: Env) -> None:
    sid = _new_draft(env, "Ship the thing")
    futuresync.run_sync(env.store, env.cfg)
    canonical = _abs(env, sid)

    # A user copies the job file (same UUID) and flips it to ready.
    copy = canonical.parent / "copy.md"
    copy.write_text(
        canonical.read_text(encoding="utf-8").replace('status: "registered"', 'status: "ready"'),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    drafts = {s.session_id for s in env.store.list_sessions() if s.draft}
    assert sid in drafts and len(drafts) == 2  # a NEW job, not a mutation of the original
    assert report.registered and report.registered[0] != sid
    assert not copy.exists()  # renamed to its fresh-hash canonical name
    assert canonical.exists()  # the original is untouched


# ---------------------------------------------------------------------------
# pad
# ---------------------------------------------------------------------------
def test_pad_ready_registers_a_job_and_resets_the_pad(env: Env) -> None:
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(session_id="", aim="Pad captured task", status="ready", repo="home/ccc"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert len(report.registered) == 1
    draft = next(s for s in env.store.list_sessions() if s.draft)
    assert draft.aim == "Pad captured task"
    assert draft.future_file
    assert futuresync._abs_path(env.cfg, draft.future_file).exists()

    padjob = parse_job_file(env.pad.read_text(encoding="utf-8"))
    assert padjob.status == "draft" and padjob.session_id == "" and padjob.aim == ""


def test_pad_draft_with_launch_ticked_registers_and_launches(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phone flow: ticking launch on the pad alone (status still draft) submits the job."""
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    calls: list[str] = []

    def fake_spawn(session_id: str) -> bool:
        calls.append(session_id)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(
            session_id="", aim="Pad tap-launch task", status="draft", repo="home/ccc"
        ).replace("launch: false", "launch: true"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert len(report.registered) == 1
    assert report.launched == report.registered == calls
    draft = next(s for s in env.store.list_sessions() if s.draft)
    assert draft.aim == "Pad tap-launch task"
    padjob = parse_job_file(env.pad.read_text(encoding="utf-8"))
    assert padjob.status == "draft" and padjob.aim == ""  # pad reset after consuming


def test_pad_error_with_launch_ticked_retries_after_fix(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error pad keeps retrying while launch is ticked: fixing the field is enough."""
    _trust_repo(env)  # tp#1528: the toggle only checks trust
    calls: list[str] = []

    def fake_spawn(session_id: str) -> bool:
        calls.append(session_id)
        return True

    monkeypatch.setattr(futuresync, "_spawn_launch", fake_spawn)
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(session_id="", aim="Fixed pad task", status="error", repo="home/ccc").replace(
            "launch: false", "launch: true"
        ),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert len(report.registered) == 1
    assert report.launched == report.registered == calls
    padjob = parse_job_file(env.pad.read_text(encoding="utf-8"))
    assert padjob.status == "draft" and padjob.aim == ""  # pad reset after consuming


def test_pad_error_with_launch_still_invalid_no_churn(env: Env) -> None:
    """A still-invalid error pad rewrites an identical block — no retrigger loop."""
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(
            session_id="", aim="Broken pad task", status="error", repo="home/does-not-exist"
        ).replace("launch: false", "launch: true"),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)
    assert report.registered == [] and report.errors

    mtime = env.pad.stat().st_mtime_ns
    futuresync.run_sync(env.store, env.cfg)
    assert env.pad.stat().st_mtime_ns == mtime  # idempotent — no mtime churn
    assert [s for s in env.store.list_sessions() if s.draft] == []


def test_pad_empty_repo_defaults_to_home(env: Env) -> None:
    """AIM-only pad capture: no repo picked ⇒ the job runs in $HOME."""
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(session_id="", aim="Homeless task", status="ready", repo=""),
        encoding="utf-8",
    )
    report = futuresync.run_sync(env.store, env.cfg)

    assert len(report.registered) == 1
    draft = next(s for s in env.store.list_sessions() if s.draft)
    assert draft.cwd == str(Path.home())
    padjob = parse_job_file(env.pad.read_text(encoding="utf-8"))
    assert padjob.status == "draft" and padjob.aim == ""  # pad reset after consuming


def test_registration_keeps_the_files_llm_choices(env: Env) -> None:
    """The pad's/file's llm_overseer + llm_exec land in the DB row (not DEFAULT_LLM)."""
    env.pad.parent.mkdir(parents=True, exist_ok=True)
    env.pad.write_text(
        serialize(
            session_id="",
            aim="Cheap pad task",
            status="ready",
            repo="home/ccc",
            llm_overseer="haiku-4.5",
            llm_exec="haiku-4.5",
        ),
        encoding="utf-8",
    )
    futuresync.run_sync(env.store, env.cfg)

    draft = next(s for s in env.store.list_sessions() if s.draft)
    assert draft.llm_overseer == "haiku-4.5"
    assert draft.llm_exec == "haiku-4.5"
