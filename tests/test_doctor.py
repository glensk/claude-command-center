"""`ccc doctor` — read-only sectioned health check.

Covers a fresh machine (nothing wired), per-feature dependency checks keyed off the
config flags, and the exit-code / rendering contract. All external probes (``which``,
launchd, session-continue resolution) are monkeypatched — nothing real is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from command_center import config, doctor, external_deps, hookroutes, install
from command_center.await_store import SourceSpec
from command_center.store import Store

_REAL_AWAIT_DEP_PATH = external_deps.await_dep_path


def _which_factory(present: set[str]):
    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in present else None

    return fake_which


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # Keep the daemon section deterministic across platforms.
    from command_center import launchd

    monkeypatch.setattr(launchd, "is_loaded", lambda: False)
    monkeypatch.setattr(launchd, "is_installed", lambda: False)
    # Never read this machine's real Automation store: the Terminal section must be −
    # ("unreadable") unless a test points it at a fake TCC.db of its own.
    monkeypatch.setattr(doctor, "_TCC_DB", tmp_path / "no-such-TCC.db")
    # A machine that really carries a managed-settings file must not flip the Stop-hook
    # coverage check to "cannot prove coverage" in these tests.
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_DARWIN", tmp_path / "no-managed.json")
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_POSIX", tmp_path / "no-managed.json")
    # The await probe CLIs: never this machine's real zoho-api.py / slack_api.py, and never
    # its real await sources. Tests opt back in with `real_await_deps` + an env override.
    monkeypatch.delenv("ZOHO_API_BIN", raising=False)
    monkeypatch.delenv("SLACK_API_BIN", raising=False)
    monkeypatch.setattr(
        external_deps, "await_dep_path", lambda _name: external_deps.DepPath(None, "not found")
    )
    monkeypatch.setattr(config, "db_path", lambda: tmp_path / "doctor-state.db")
    # The pytest shell's own terminal must not raise the Ghostty mismatch row.
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.delenv("GHOSTTY_RESOURCES_DIR", raising=False)


def _statuses(section: doctor.Section) -> dict[str, str]:
    return {c.label: c.status for c in section.checks}


def _feat(cfg: config.Config, label: str) -> str:
    """Status of a single feature check, by label."""
    return _statuses(doctor._section_features(cfg))[label]


# ------------------------------ fresh machine ------------------------------ #
def test_fresh_machine_reports_missing_without_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory(set()))
    report = doctor.build_report(config.Config())  # all-inert defaults
    text = doctor.render(report)
    assert "hooks wired" in text and "statusline wired" in text
    # Nothing is wired on a fresh machine → those are ❌ → exit 1.
    assert report.exit_code == 1
    assert "❌" in text


def test_render_never_raises_with_no_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"claude"}))
    # No config.toml, no settings.json — just defaults; must produce a report.
    out = doctor.render(doctor.build_report())
    assert "Core" in out and "Features & dependencies" in out


# ------------------------------ wiring reflects settings ------------------------------ #
def test_wiring_ok_after_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "ccc_binary", lambda: "/opt/ccc")
    install.install_hooks()
    install.install_statusline()
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"claude", "osascript"}))
    section = next(
        s for s in doctor.build_report(config.Config()).sections if s.title.startswith("Wiring")
    )
    statuses = _statuses(section)
    assert statuses["hooks wired"] == doctor.OK
    assert statuses["statusline wired"] == doctor.OK


# ------------------------------ per-feature dependency checks ------------------------------ #
def test_copilot_usage_flag_drives_gh_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"osascript"}))  # no gh
    on = _statuses(doctor._section_features(config.Config(copilot_usage=True)))
    assert on["copilot_usage → gh"] == doctor.FAIL
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"gh", "osascript"}))
    ok = _statuses(doctor._section_features(config.Config(copilot_usage=True)))
    assert ok["copilot_usage → gh"] == doctor.OK
    # Disabled → not-applicable, never a failure.
    off = _statuses(doctor._section_features(config.Config(copilot_usage=False)))
    assert off["copilot_usage → gh"] == doctor.NA


def test_codex_usage_flag_drives_the_auth_json_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One check per configured CODEX_HOME: the live fetch needs a readable auth.json."""
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    # Disabled → not-applicable, never a failure (and no per-home rows at all).
    off = _statuses(doctor._section_features(config.Config(codex_usage=False)))
    assert off["codex_usage → auth.json"] == doctor.NA

    on = _statuses(doctor._section_features(config.Config(codex_usage=True)))
    assert on["codex_usage → auth.json (default)"] == doctor.FAIL  # no auth.json yet

    codex_home.mkdir(parents=True)
    (codex_home / "auth.json").write_text("{}", encoding="utf-8")
    ok = _statuses(doctor._section_features(config.Config(codex_usage=True)))
    assert ok["codex_usage → auth.json (default)"] == doctor.OK


def test_llm_router_check() -> None:
    assert _feat(config.Config(llm_custom_command=""), "LLM router") == doctor.NA
    assert _feat(config.Config(llm_custom_command="ai prompt"), "LLM router") == doctor.OK


def test_resume_halted_checks_session_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import resume

    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"osascript"}))
    monkeypatch.setattr(resume, "_resolve_continue_script", lambda cfg: "")
    cfg = config.Config(resume_halted=True)
    assert _feat(cfg, "resume_halted → session-continue") == doctor.FAIL
    monkeypatch.setattr(
        resume, "_resolve_continue_script", lambda cfg: "/x/claude-session-continue"
    )
    assert _feat(cfg, "resume_halted → session-continue") == doctor.OK


def test_vault_features_check_vault_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"osascript"}))
    missing = config.Config(future_files=True, vault_root=str(tmp_path / "nope"))
    assert _feat(missing, "vault features → vault_root") == doctor.FAIL
    present = config.Config(future_pad_enabled=True, vault_root=str(tmp_path))
    assert _feat(present, "vault features → vault_root") == doctor.OK


def test_launcher_dependency_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory(set()))  # neither present
    iterm = _statuses(doctor._section_features(config.Config(launcher="iterm")))
    assert iterm["launcher=iterm → osascript"] == doctor.FAIL
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"tmux"}))
    tmux = _statuses(doctor._section_features(config.Config(launcher="tmux")))
    assert tmux["launcher=tmux → tmux"] == doctor.OK
    ghostty = _statuses(doctor._section_features(config.Config(launcher="ghostty")))
    assert ghostty["launcher=ghostty → osascript"] == doctor.FAIL
    assert "launcher=ghostty" not in ghostty  # no "unknown launcher" row
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"osascript"}))
    ghostty = _statuses(doctor._section_features(config.Config(launcher="ghostty")))
    assert ghostty["launcher=ghostty → osascript"] == doctor.OK


# ------------------------------ daemon section: platform-aware ------------------------------ #
def test_daemon_section_reports_launchd_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import launchd

    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(launchd, "is_loaded", lambda: True)
    monkeypatch.setattr(launchd, "is_installed", lambda: True)
    statuses = _statuses(doctor._section_daemon())
    assert "launchd agent loaded" in statuses
    assert statuses["launchd agent loaded"] == doctor.OK


def test_daemon_section_reports_systemd_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import systemdunit

    monkeypatch.setattr(doctor.sys, "platform", "linux")
    monkeypatch.setattr(systemdunit, "is_active", lambda cfg=None: True)
    monkeypatch.setattr(systemdunit, "is_installed", lambda cfg=None: True)
    statuses = _statuses(doctor._section_daemon())
    assert "systemd --user timer active" in statuses
    assert statuses["systemd --user timer active"] == doctor.OK


def test_daemon_section_systemd_installed_but_inactive_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import systemdunit

    monkeypatch.setattr(doctor.sys, "platform", "linux")
    monkeypatch.setattr(systemdunit, "is_active", lambda cfg=None: False)
    monkeypatch.setattr(systemdunit, "is_installed", lambda cfg=None: True)
    statuses = _statuses(doctor._section_daemon())
    assert statuses["systemd --user timer"] == doctor.FAIL


def test_daemon_section_na_on_other_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.sys, "platform", "freebsd")
    statuses = _statuses(doctor._section_daemon())
    assert statuses["daemon service"] == doctor.NA


# ------------------------- Stop-hook timeout coverage ------------------------- #
_CCC_STOP = "/opt/ccc hook stop"
_CCC_RELEASE = "/opt/ccc hook release-locks"


def _stop_settings(*commands: str) -> dict:
    """A settings dict whose Stop event lists *commands*, one per group, in order."""
    return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c}]} for c in commands]}}


def _stop_entries(*entries: dict) -> dict:
    """A settings dict whose Stop event lists *entries* verbatim (timeouts, odd types, …)."""
    return {"hooks": {"Stop": [{"hooks": [dict(entry)]} for entry in entries]}}


def _barrier_wait(seconds: int) -> None:
    cfg = config.load_config()
    cfg.stop_barrier_wait_sec = seconds
    config.save_config(cfg)


def test_stop_timeout_coverage_na_when_release_locks_not_wired() -> None:
    """Nothing to cover: without ccc's lease hook there is no window to compare against."""
    assert doctor._stop_hook_timeout_coverage_check({}).status == doctor.NA
    check = doctor._stop_hook_timeout_coverage_check(_stop_settings("/only/foreign.sh"))
    assert check.status == doctor.NA and "not wired" in check.detail


def test_stop_timeout_coverage_na_on_an_entry_it_cannot_read() -> None:
    """A non-``command`` (or empty) Stop entry may do anything — never claim coverage."""
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "prompt", "command": "/foreign/thing.sh", "timeout": 5},
    )
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.NA and "cannot prove coverage" in check.detail
    empty = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE}, {"type": "command", "command": ""}
    )
    assert doctor._stop_hook_timeout_coverage_check(empty).status == doctor.NA


def test_stop_timeout_coverage_na_when_a_plugin_may_add_stop_hooks() -> None:
    """An enabled plugin registers hooks in a file ccc never reads (measured: openai-codex)."""
    settings = _stop_settings(_CCC_STOP, _CCC_RELEASE, "/my/commit.sh")
    settings["enabledPlugins"] = {"codex@openai-codex": True}
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.NA
    assert "1 enabled plugin" in check.detail and "cannot read" in check.detail


def test_stop_timeout_coverage_na_when_managed_settings_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed-settings file is a scope ccc can neither read nor enumerate."""
    managed = tmp_path / "managed-settings.json"
    managed.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_DARWIN", managed)
    monkeypatch.setattr(doctor, "_MANAGED_SETTINGS_POSIX", managed)
    check = doctor._stop_hook_timeout_coverage_check(_stop_settings(_CCC_RELEASE, "/my/commit.sh"))
    assert check.status == doctor.NA and "managed settings" in check.detail


def test_stop_timeout_coverage_fails_even_when_a_scope_is_unreadable() -> None:
    """A readable 300 s hook is a FAIL whatever else is invisible — NA would hide it.

    An unenumerable plugin scope can only push the true maximum HIGHER; it can never make a
    hook ccc CAN see safe, so the blocker is appended to the finding instead of replacing it.
    """
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "command", "command": "/bin/zsh /me/auto-commit-after-turn.sh", "timeout": 300},
    )
    settings["enabledPlugins"] = {"codex@openai-codex": True}
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.FAIL
    assert "auto-commit-after-turn.sh" in check.detail and "300s" in check.detail
    assert "and 1 enabled plugin may add Stop hooks ccc cannot read" in check.detail


def test_stop_timeout_coverage_na_still_reports_what_is_measurable() -> None:
    """An NA that measures nothing is a wasted check: name the longest READABLE timeout."""
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "command", "command": "/my/lint.sh", "timeout": 30},
    )
    settings["enabledPlugins"] = {"codex@openai-codex": True}
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.NA
    assert "1 enabled plugin" in check.detail
    assert "30s" in check.detail and "180s" in check.detail and "lint.sh" in check.detail


def test_stop_timeout_coverage_ok_below_the_barrier_and_says_it_is_only_an_upper_bound() -> None:
    """A declared timeout bounds the hook; it is NOT proof the hook finished — say so."""
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "command", "command": "/my/commit.sh", "timeout": 120},
        {"type": "command", "command": "/my/lint.sh", "timeout": 30},
    )
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.OK
    assert "120s" in check.detail and "commit.sh" in check.detail
    assert "upper bound" in check.detail


def test_stop_timeout_coverage_fails_when_a_foreign_hook_outlives_the_lease() -> None:
    """A 300 s auto-commit against a 180 s lease: the locks free themselves mid-commit."""
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "command", "command": "/bin/zsh /me/auto-commit-after-turn.sh", "timeout": 300},
    )
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.FAIL
    assert "auto-commit-after-turn.sh" in check.detail
    assert "300s" in check.detail and "180s" in check.detail
    assert "stop_barrier_wait_sec" in check.detail


def test_stop_timeout_coverage_normalizes_an_omitted_timeout_to_claude_codes_default() -> None:
    """No `timeout` key means Claude Code's own default (60 s), not "no limit" and not 0."""
    settings = _stop_entries(
        {"type": "command", "command": _CCC_RELEASE},
        {"type": "command", "command": "/my/commit.sh"},
    )
    assert doctor.CLAUDE_HOOK_DEFAULT_TIMEOUT_SEC == 60
    _barrier_wait(30)
    check = doctor._stop_hook_timeout_coverage_check(settings)
    assert check.status == doctor.FAIL and "60s" in check.detail and "30s" in check.detail
    _barrier_wait(180)
    assert doctor._stop_hook_timeout_coverage_check(settings).status == doctor.OK


def test_stop_timeout_coverage_ok_without_any_foreign_stop_hook() -> None:
    """ccc's own entries are not measured against the window they define."""
    check = doctor._stop_hook_timeout_coverage_check(_stop_settings(_CCC_STOP, _CCC_RELEASE))
    assert check.status == doctor.OK and "no foreign Stop hooks" in check.detail


def test_exit_code_zero_when_no_failures() -> None:
    healthy = doctor.Report(
        [doctor.Section("x", [doctor.Check(doctor.OK, "a"), doctor.Check(doctor.NA, "b")])]
    )
    assert healthy.exit_code == 0
    broken = doctor.Report([doctor.Section("x", [doctor.Check(doctor.FAIL, "a")])])
    assert broken.exit_code == 1


# ------------------------- Terminal section (tp#90) ------------------------- #
def _tcc_db(path: Path, rows: list[tuple[str, str, int, int, str]]) -> Path:
    """A fake TCC.db with only the columns the doctor reads."""
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE access (service TEXT, client TEXT, client_type INTEGER, "
        "auth_value INTEGER, indirect_object_identifier TEXT)"
    )
    conn.executemany("INSERT INTO access VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


_AE, _ITERM = "kTCCServiceAppleEvents", "com.googlecode.iterm2"


def test_tcc_grant_verdicts(tmp_path: Path) -> None:
    db = _tcc_db(
        tmp_path / "TCC.db",
        [
            (_AE, "/py/allowed", 1, 2, _ITERM),
            (_AE, "/py/denied", 1, 0, _ITERM),
            (_AE, "/py/terminal-only", 1, 2, "com.apple.Terminal"),
        ],
    )
    grant = doctor._tcc_apple_events_grant
    assert grant("/py/allowed", db) == "allowed"
    assert grant("/py/denied", db) == "denied"
    assert (
        grant("/py/terminal-only", db) == "unknown"
    )  # a grant for Terminal.app is not one for iTerm2
    assert grant("/py/never-asked", db) == "unknown"
    assert grant("/py/allowed", tmp_path / "missing.db") == "unreadable"
    junk = tmp_path / "junk.db"
    junk.write_text("not a database", encoding="utf-8")
    assert grant("/py/allowed", junk) == "unreadable"


def test_terminal_section_fails_only_on_an_explicit_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import sys

    from command_center import terminal

    exe = os.path.realpath(sys.executable)
    label = "Automation grant → iTerm2 (ccc's interpreter)"
    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(doctor, "_iterm2_present", lambda: True)
    monkeypatch.setattr(doctor, "_iterm_api_server_enabled", lambda: True)
    monkeypatch.setattr(terminal, "is_iterm_api_auth_tcc_free", lambda: False)

    monkeypatch.setattr(
        doctor, "_TCC_DB", _tcc_db(tmp_path / "denied.db", [(_AE, exe, 1, 0, _ITERM)])
    )
    section = doctor._section_terminal()
    assert _statuses(section)[label] == doctor.FAIL
    assert _statuses(section)["Python-API rung TCC-free"] == doctor.NA
    assert _statuses(section)["iTerm2 Python API server"] == doctor.OK

    monkeypatch.setattr(
        doctor, "_TCC_DB", _tcc_db(tmp_path / "allowed.db", [(_AE, exe, 1, 2, _ITERM)])
    )
    assert _statuses(doctor._section_terminal())[label] == doctor.OK

    monkeypatch.setattr(doctor, "_TCC_DB", _tcc_db(tmp_path / "empty.db", []))
    assert _statuses(doctor._section_terminal())[label] == doctor.NA  # never asked: informational

    monkeypatch.setattr(doctor, "_TCC_DB", tmp_path / "absent.db")
    assert _statuses(doctor._section_terminal())[label] == doctor.NA  # unreadable: informational

    monkeypatch.setattr(terminal, "is_iterm_api_auth_tcc_free", lambda: True)
    assert _statuses(doctor._section_terminal())["Python-API rung TCC-free"] == doctor.OK

    monkeypatch.setattr(doctor.sys, "platform", "linux")
    assert {c.status for c in doctor._section_terminal().checks} == {doctor.NA}


def test_report_includes_the_terminal_section(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"claude"}))
    assert "Terminal (iTerm2 launch path)" in doctor.render(doctor.build_report(config.Config()))


# ------------------------- Terminal section: Ghostty (tp#3396 B5) ------------------------- #
_GHOSTTY = "com.mitchellh.ghostty"
_G_GRANT = "Automation grant → Ghostty (ccc's interpreter)"
_MISMATCH = "this shell's terminal"


@pytest.fixture
def _mac(monkeypatch: pytest.MonkeyPatch) -> None:
    """A macOS host with both apps and osascript, the iTerm2 probes stubbed (no Apple events)."""
    from command_center import terminal

    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    monkeypatch.setattr(doctor, "_iterm2_present", lambda: True)
    monkeypatch.setattr(doctor, "_ghostty_present", lambda: True)
    monkeypatch.setattr(doctor, "_iterm_api_server_enabled", lambda: True)
    monkeypatch.setattr(terminal, "is_iterm_api_auth_tcc_free", lambda: False)
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"osascript"}))


def _ghostty_section() -> doctor.Section:
    return doctor._section_terminal(config.Config(launcher="ghostty"))


def test_ghostty_bundle_id_mirrors_terminal() -> None:
    from command_center import terminal

    assert doctor._GHOSTTY_BUNDLE_ID == terminal.GHOSTTY_BUNDLE_ID == _GHOSTTY


def test_tcc_grant_reads_the_named_bundle_only(tmp_path: Path) -> None:
    db = _tcc_db(
        tmp_path / "TCC.db",
        [
            (_AE, "/py/g", 1, 2, _GHOSTTY),
            (_AE, "/py/i", 1, 2, _ITERM),
            (_AE, "/py/d", 1, 0, _GHOSTTY),
        ],
    )
    grant = doctor._tcc_apple_events_grant
    assert grant("/py/g", db, bundle_id=_GHOSTTY) == "allowed"
    assert grant("/py/g", db) == "unknown"  # default bundle stays iTerm2
    assert grant("/py/i", db, bundle_id=_GHOSTTY) == "unknown"  # an iTerm2 grant is not Ghostty's
    assert grant("/py/d", db, bundle_id=_GHOSTTY) == "denied"


def test_ghostty_section_grant_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _mac: None
) -> None:
    import os
    import sys

    exe = os.path.realpath(sys.executable)
    section = _ghostty_section()
    assert section.title == "Terminal (Ghostty launch path)"
    rows = {c.label: c for c in section.checks}
    assert rows["Ghostty app"].status == doctor.OK and rows["osascript"].status == doctor.OK
    # No TCC.db (the _isolate default): unknown, informational.
    assert rows[_G_GRANT].status == doctor.NA and "unknown" in rows[_G_GRANT].detail
    assert "`ccc terminal-probe -j`" in rows["proof"].detail
    assert "it must report `ghostty`" in rows["proof"].detail
    assert rows["proof"].status == doctor.NA
    # The iTerm2 rows are informational when iTerm2 is installed but not selected.
    assert rows["Automation grant → iTerm2 (ccc's interpreter)"].status == doctor.NA
    assert rows["iTerm2 Python API server"].status == doctor.NA
    assert _MISMATCH not in rows

    cases = [
        ("allowed.db", 2, doctor.OK, "for this executable only"),
        ("denied.db", 0, doctor.FAIL, "DENIED"),
    ]
    for name, auth, status, words in cases:
        db = _tcc_db(tmp_path / name, [(_AE, exe, 1, auth, _GHOSTTY)])
        monkeypatch.setattr(doctor, "_TCC_DB", db)
        check = {c.label: c for c in _ghostty_section().checks}[_G_GRANT]
        assert check.status == status and words in check.detail and exe in check.detail

    # A row for another client (or only for iTerm2) is no evidence: unknown.
    db = _tcc_db(
        tmp_path / "other.db", [(_AE, "/other/python", 1, 2, _GHOSTTY), (_AE, exe, 1, 2, _ITERM)]
    )
    monkeypatch.setattr(doctor, "_TCC_DB", db)
    assert _statuses(_ghostty_section())[_G_GRANT] == doctor.NA
    # An iTerm2 denial does not fail a ghostty-configured report.
    db = _tcc_db(tmp_path / "itd.db", [(_AE, exe, 1, 0, _ITERM)])
    monkeypatch.setattr(doctor, "_TCC_DB", db)
    assert doctor.FAIL not in {c.status for c in _ghostty_section().checks}
    # Unreadable store: unknown, informational.
    junk = tmp_path / "junk.db"
    junk.write_text("not a database", encoding="utf-8")
    monkeypatch.setattr(doctor, "_TCC_DB", junk)
    check = {c.label: c for c in _ghostty_section().checks}[_G_GRANT]
    assert check.status == doctor.NA and "unreadable" in check.detail


def test_ghostty_section_missing_app_or_osascript_fails(
    monkeypatch: pytest.MonkeyPatch, _mac: None
) -> None:
    monkeypatch.setattr(doctor, "_ghostty_present", lambda: False)
    monkeypatch.setattr(doctor, "_iterm2_present", lambda: False)
    rows = _statuses(_ghostty_section())
    assert rows["Ghostty app"] == doctor.FAIL
    assert _G_GRANT not in rows and "proof" in rows
    assert not any("iTerm2" in label for label in rows)  # iTerm2 absent: no iTerm2 rows
    monkeypatch.setattr(doctor.shutil, "which", _which_factory(set()))
    assert _statuses(_ghostty_section())["osascript"] == doctor.FAIL


@pytest.mark.parametrize("on_path", [True, False])
def test_term_open_section_checks_the_launcher_command(
    monkeypatch: pytest.MonkeyPatch, _mac: None, on_path: bool
) -> None:
    """tp#3467 B6: ``launcher = "term-open"`` has its own section; the one row it owns is
    whether ``term_open_cmd`` resolves (its grant is the launcher's ``probe``)."""
    from command_center import termopen

    monkeypatch.setattr(termopen.shutil, "which", lambda n: f"/opt/bin/{n}" if on_path else None)
    cfg = config.Config(launcher="term-open")
    section = doctor._section_terminal(cfg)
    assert section.title == "Terminal (term-open launch path)"
    expected = doctor.OK if on_path else doctor.FAIL
    assert _statuses(section)["term-open launcher"] == expected


@pytest.mark.parametrize(
    ("env", "launcher", "warns"),
    [
        ({"TERM_PROGRAM": "ghostty"}, "iterm", True),
        ({"GHOSTTY_RESOURCES_DIR": "/x/ghostty"}, "iterm", True),  # e.g. tmux inside Ghostty
        ({"TERM_PROGRAM": "ghostty"}, "tmux", True),
        ({"TERM_PROGRAM": "ghostty"}, "ghostty", False),
        ({"TERM_PROGRAM": "iTerm.app"}, "iterm", False),
        ({}, "iterm", False),
    ],
)
def test_mismatch_row(
    monkeypatch: pytest.MonkeyPatch, _mac: None, env: dict[str, str], launcher: str, warns: bool
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    checks = {c.label: c for c in doctor._section_terminal(config.Config(launcher=launcher)).checks}
    if not warns:
        assert _MISMATCH not in checks
        return
    check = checks[_MISMATCH]
    assert check.status == doctor.WARN
    assert check.detail == (
        f'this shell runs in Ghostty but launcher = "{launcher}" — tabs from here may be '
        "refused; run `ccc config set launcher ghostty`"
    )
    assert "-1743" not in check.detail


def test_iterm_backend_rows_unchanged_beside_the_mismatch(
    monkeypatch: pytest.MonkeyPatch, _mac: None
) -> None:
    before = [c.label for c in doctor._section_terminal(config.Config(launcher="iterm")).checks]
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    after = [c.label for c in doctor._section_terminal(config.Config(launcher="iterm")).checks]
    assert after == [_MISMATCH, *before]
    assert "Ghostty app" not in after and "other launchd launchers" in after


def test_build_report_passes_the_config_to_the_terminal_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"claude"}))
    text = doctor.render(doctor.build_report(config.Config(launcher="ghostty")))
    assert "Terminal (Ghostty launch path)" in text and "unknown launcher" not in text


@pytest.mark.parametrize("launcher", ["iterm", "ghostty", "tmux"])
def test_doctor_sends_no_apple_events(
    monkeypatch: pytest.MonkeyPatch, _mac: None, launcher: str
) -> None:
    """Doctor is passive (tp#3396 D8): building the report never runs an AppleScript."""
    from command_center import peek, terminal

    calls: list[str] = []

    def record(name: str):
        def fake(*_args: object, **_kwargs: object) -> None:
            calls.append(name)
            raise AssertionError(f"doctor called {name}")

        return fake

    monkeypatch.setattr(terminal, "_osascript", record("_osascript"))
    monkeypatch.setattr(terminal, "_osascript_detailed", record("_osascript_detailed"))
    monkeypatch.setattr(peek, "_osascript", record("peek._osascript"))
    monkeypatch.setattr(terminal, "delivery_channel_health", record("delivery_channel_health"))
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    doctor.render(doctor.build_report(config.Config(launcher=launcher)))
    assert not calls


# ------------------------- Spawn fast path (tp#115) ------------------------- #
def _write_settings(home: Path, settings: dict) -> None:
    import json

    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


def _fast_path(home: Path, monkeypatch: pytest.MonkeyPatch, settings: dict) -> dict[str, str]:
    """The Spawn-fast-path statuses for *settings*, with *home* as $HOME (readable scripts)."""
    monkeypatch.setenv("HOME", str(home))
    _write_settings(home, settings)
    section = doctor._section_fast_path()
    assert doctor.FAIL not in {c.status for c in section.checks}  # informational only
    return _statuses(section)


def test_fast_path_reads_cccs_own_statusline_from_its_state_not_its_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chained ccc statusLine is `statusline` by construction — no text parsing.

    The chain script deliberately does NOT exist here: were the section reading it, the
    missing file would surface as an indeterminate row instead of a plain ✅.
    """
    chain = install.chain_script_path()
    statuses = _fast_path(
        tmp_path,
        monkeypatch,
        {"statusLine": {"type": "command", "command": f"bash {chain}"}},
    )
    assert statuses == {"ccc statusline": doctor.OK}


def test_fast_path_follows_one_indirection_into_a_foreign_statusline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign status line's script is the case only text can answer."""
    script = tmp_path / "my-statusline.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "# ccc install-statusline is not run here\n"
        '"$CCC_BIN" statusline --print-glyph\n'
        'ccc aim --session "$sid" --format bar\n'
        "ccc frobnicate\n"
        'ccc "$cmd"\n',
        encoding="utf-8",
    )
    statuses = _fast_path(
        tmp_path,
        monkeypatch,
        {"statusLine": {"type": "command", "command": f"bash {script}"}},
    )
    assert statuses["ccc statusline"] == doctor.OK
    assert statuses["ccc aim"] == doctor.OK
    assert statuses["ccc frobnicate"] == doctor.NA  # full parser — visible, not broken
    assert statuses["spawned ccc commands"] == doctor.NA  # `ccc "$cmd"` is indeterminate
    assert "ccc install-statusline" not in statuses  # a comment line is not a spawn


def test_fast_path_follows_a_foreign_hook_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook_script = tmp_path / "cc-hook.sh"
    hook_script.write_text('#!/usr/bin/env bash\nccc hook "${1:-}" || true\n', encoding="utf-8")
    statuses = _fast_path(
        tmp_path,
        monkeypatch,
        {"hooks": {"Stop": [{"hooks": [{"command": f"bash {hook_script}"}]}]}},
    )
    assert statuses == {"ccc hook": doctor.OK}


def test_fast_path_says_so_when_nothing_spawns_ccc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses = _fast_path(tmp_path, monkeypatch, {})
    assert statuses == {"spawned ccc commands": doctor.NA}
    detail = doctor._section_fast_path().checks[0].detail
    assert "none found" in detail


def test_report_includes_the_fast_path_section(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", _which_factory({"claude"}))
    assert "Spawn fast path" in doctor.render(doctor.build_report(config.Config()))


# ------------------- hook wiring exactness / duplicate path (tp#222) ------------------- #
#: A hand-wired forwarder: foreign to the installer, yet it spawns `ccc hook` itself.
_FORWARDER_BODY = '#!/usr/bin/env bash\nccc hook "${1:-}" || true\n'
#: A wrapper that execs its own arguments — the hook behind `--` is invisible in its body.
_WRAPPER_BODY = '#!/bin/bash\n"$@"\n'


def _ccc_wiring() -> dict:
    """settings.json holding exactly ccc's own hook entries (`/opt/ccc hook <event>`)."""
    return install.build_hooks_settings({}, "/opt/ccc", uninstall=False)


def _with_hook(settings: dict, event: str, command: str) -> dict:
    """*settings* plus one extra hook *command* wired on *event*."""
    groups = settings.setdefault("hooks", {}).setdefault(event, [])
    groups.append({"hooks": [{"type": "command", "command": command}]})
    return settings


def _script(home: Path, name: str, body: str) -> Path:
    path = home / name
    path.write_text(body, encoding="utf-8")
    return path


def _wiring(home: Path, monkeypatch: pytest.MonkeyPatch, settings: dict) -> doctor.Section:
    """The Wiring section for *settings*, with *home* as $HOME (readable hook scripts)."""
    monkeypatch.setenv("HOME", str(home))
    _write_settings(home, settings)
    return doctor._section_wiring()


def _detail(section: doctor.Section, label: str) -> str:
    return next(c.detail for c in section.checks if c.label == label)


def test_duplicate_hook_path_flags_a_foreign_forwarder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The incident shape: a `cc-hook.sh <event>` entry next to ccc's own direct ones."""
    script = _script(tmp_path, "cc-hook.sh", _FORWARDER_BODY)
    section = _wiring(
        tmp_path,
        monkeypatch,
        _with_hook(_ccc_wiring(), "SessionStart", f"{script} session-start"),
    )
    assert _statuses(section)["duplicate hook path"] == doctor.FAIL
    detail = _detail(section, "duplicate hook path")
    assert "cc-hook.sh" in detail and "twice" in detail
    # ccc's own wiring is untouched and complete — only the extra path is the problem.
    assert _statuses(section)["hooks wired"] == doctor.OK


def test_duplicate_hook_path_sees_through_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run-stop-hook.sh "label" -- <forwarder> stop`: the wrapper's body says nothing."""
    forwarder = _script(tmp_path, "cc-hook.sh", _FORWARDER_BODY)
    wrapper = _script(tmp_path, "run-stop-hook.sh", _WRAPPER_BODY)
    section = _wiring(
        tmp_path,
        monkeypatch,
        _with_hook(_ccc_wiring(), "Stop", f'{wrapper} "cc-hook stop" -- {forwarder} stop'),
    )
    assert _statuses(section)["duplicate hook path"] == doctor.FAIL
    assert "cc-hook.sh" in _detail(section, "duplicate hook path")


def test_duplicate_hook_path_ok_for_cccs_own_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    section = _wiring(tmp_path, monkeypatch, _ccc_wiring())
    assert _statuses(section)["duplicate hook path"] == doctor.OK
    assert "only path" in _detail(section, "duplicate hook path")


def test_duplicate_hook_path_ignores_an_unrelated_foreign_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain commit hook does not reach ccc — it must not colour the check at all."""
    section = _wiring(tmp_path, monkeypatch, _with_hook(_ccc_wiring(), "Stop", "/my/commit.sh"))
    assert _statuses(section)["duplicate hook path"] == doctor.OK


def test_duplicate_hook_path_is_na_for_a_dynamic_foreign_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command built at runtime could hide anything: informational, never ❌."""
    section = _wiring(tmp_path, monkeypatch, _with_hook(_ccc_wiring(), "Stop", 'bash -c "$X"'))
    assert _statuses(section)["duplicate hook path"] == doctor.NA
    assert "unresolved" in _detail(section, "duplicate hook path")


def test_hooks_wired_fails_on_a_duplicated_ccc_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two identical ccc entries run ccc twice — a set of hook-args cannot see that."""
    section = _wiring(
        tmp_path, monkeypatch, _with_hook(_ccc_wiring(), "Stop", "/opt/ccc hook stop")
    )
    assert _statuses(section)["hooks wired"] == doctor.FAIL
    assert "Stop/stop \u00d72" in _detail(section, "hooks wired")


def test_hooks_wired_ok_only_for_the_exact_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    section = _wiring(tmp_path, monkeypatch, _ccc_wiring())
    assert _statuses(section)["hooks wired"] == doctor.OK
    assert "exactly once" in _detail(section, "hooks wired")


def test_foreign_hook_routes_classifies_offender_unknown_and_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared helper itself: (offenders, indeterminate) by display name."""
    monkeypatch.setenv("HOME", str(tmp_path))
    forwarder = _script(tmp_path, "cc-hook.sh", _FORWARDER_BODY)
    dynamic = _script(tmp_path, "dyn.sh", '#!/usr/bin/env bash\nccc "$1"\n')
    commands = [
        "/opt/ccc hook stop",  # ccc's own: never a duplicate path to itself
        f"{forwarder} stop",
        f"bash {dynamic}",
        "/my/commit.sh",
    ]
    offenders, indeterminate = hookroutes.foreign_hook_routes(
        commands, lambda cmd: cmd.startswith("/opt/ccc ")
    )
    assert offenders == ["cc-hook.sh"]
    assert indeterminate == ["dyn.sh"]
    assert hookroutes.foreign_hook_routes(["/my/commit.sh"], lambda _c: False) == ([], [])


# ------------------------------ launch-check scrubber ------------------------------ #
def test_scrubber_check_states(tmp_path: Path) -> None:
    from scrubstub import stub_scrubber

    label = "launch check → scrubber"
    assert _feat(config.Config(), label) == doctor.NA  # check disarmed → never probed
    assert (
        _feat(
            config.Config(launch_secret_check=True, mirror_scrub_cmd="/nonexistent/x scrub"),
            label,
        )
        == doctor.FAIL
    )
    stub = stub_scrubber(tmp_path)
    cfg = config.Config(launch_secret_check=True, mirror_scrub_cmd=stub.scrub_cmd)
    check = {c.label: c for c in doctor._section_features(cfg).checks}[label]
    assert check.status == doctor.OK and check.detail == str(stub.path)


# ------------------------------ panel server row (tp#70 S5a) ------------------------------ #
def _panel_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, installed: bool) -> str:
    from command_center import launchd

    plist = tmp_path / "panel.plist"
    if installed:
        plist.write_text("x")
    monkeypatch.setattr(launchd, "panel_server_plist_path", lambda cfg=None: plist)
    check = doctor._panel_server_check()  # pylint: disable=protected-access
    return check.status


def test_panel_server_row_states(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    from command_center import panelserver as ps

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CCC_HOME", raising=False)
    p = ps.paths()
    assert _panel_row(monkeypatch, tmp_path, installed=False) == doctor.NA
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.FAIL  # no pidfile
    ps.write_pidfile(p, os.getpid(), "ready", ps.code_stamp())
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.OK
    ps.write_pidfile(p, os.getpid(), "busy", ps.code_stamp())
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.OK
    ps.write_pidfile(p, os.getpid(), "degraded", ps.code_stamp())
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.FAIL
    ps.write_pidfile(p, os.getpid(), "ready", 0)  # stale code stamp
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.FAIL
    with subprocess.Popen([sys.executable, "-c", "pass"]) as proc:
        proc.wait()
    ps.write_pidfile(p, proc.pid, "ready", ps.code_stamp())  # dead
    assert _panel_row(monkeypatch, tmp_path, installed=True) == doctor.FAIL


# ------------------------------ ccc await probe dependencies ------------------------------ #
@pytest.fixture
def real_await_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external_deps, "await_dep_path", _REAL_AWAIT_DEP_PATH)


def _stub(path: Path, *, executable: bool = True) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _dep_rows() -> dict[str, doctor.Check]:
    return {c.label: c for c in doctor._await_dep_checks()}


def _only(section_checks: list[doctor.Check]) -> doctor.Report:
    return doctor.Report([doctor.Section("t", section_checks)])


def test_missing_await_clis_warn_without_failing() -> None:
    rows = _dep_rows()
    zoho, slack = rows["await -z → zoho-api.py"], rows["await -S → slack_api.py"]
    assert zoho.status == slack.status == doctor.WARN
    assert "ZOHO_API_BIN" in zoho.detail and "ccc await -z" in zoho.detail
    assert "SLACK_API_BIN" in slack.detail
    report = _only(list(rows.values()))
    assert report.exit_code == 0 and report.warnings == 2
    assert doctor.render(report).endswith("⚠️ ccc doctor: 2 warning(s) (see ⚠️ above)")


@pytest.mark.usefixtures("real_await_deps")
def test_await_cli_via_env_override_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOHO_API_BIN", str(_stub(tmp_path / "zoho-api.py")))
    zoho = _dep_rows()["await -z → zoho-api.py"]
    assert zoho.status == doctor.OK
    assert str(tmp_path / "zoho-api.py") in zoho.detail and "path only" in zoho.detail


@pytest.mark.usefixtures("real_await_deps")
def test_await_cli_not_executable_or_directory_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOHO_API_BIN", str(_stub(tmp_path / "zoho-api.py", executable=False)))
    (tmp_path / "slack_api.py").mkdir()
    monkeypatch.setenv("SLACK_API_BIN", str(tmp_path / "slack_api.py"))
    rows = _dep_rows()
    assert rows["await -z → zoho-api.py"].status == doctor.WARN
    assert "not executable" in rows["await -z → zoho-api.py"].detail
    assert "not a regular file" in rows["await -S → slack_api.py"].detail


def test_await_cli_check_crash_is_one_warn_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_name: str) -> external_deps.DepPath:
        raise RuntimeError("boom")

    monkeypatch.setattr(external_deps, "await_dep_path", boom)
    assert {c.detail for c in doctor._await_dep_checks()} == {"check failed: boom"}


def test_verdict_line_precedence() -> None:
    warn = doctor.Check(doctor.WARN, "w")
    fail = doctor.Check(doctor.FAIL, "f")
    ok = doctor.Check(doctor.OK, "o")
    assert doctor.render(_only([warn, fail])).endswith("❌ ccc doctor: issues found (see ❌ above)")
    assert doctor.render(_only([ok])).endswith("✅ ccc doctor: all good")
    assert "  ⚠️ w" in doctor.render(_only([warn]))


# ------------------------------ pinned await source paths ------------------------------ #
NOW = 1_900_000_000


def _store() -> Store:
    store = Store(config.db_path())
    store.ensure("s1", cwd="/repo")
    store.ensure("s2", cwd="/repo")
    return store


def _arm(store: Store, *specs: SourceSpec, session_id: str = "s1") -> int:
    return store.arm_await(
        session_id,
        config_dir="",
        cwd="/repo",
        no_codex=False,
        prompt_template="{event}",
        until_epoch=NOW + 3600,
        sources=list(specs),
        now=NOW,
    )


def _zoho(exe: object) -> SourceSpec:
    return SourceSpec(kind="zoho-reply", spec={"exe": exe, "ticket": "209"}, watermark="1:a")


def _slack(exe: object) -> SourceSpec:
    return SourceSpec(kind="slack-dm", spec={"exe": exe, "user_id": "U1AB"}, watermark="5.0")


def _schema_and_counts(path: Path) -> tuple[list[tuple], tuple[int, int]]:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        counts = (
            conn.execute("SELECT COUNT(*) FROM await_groups").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM await_sources").fetchone()[0],
        )
    finally:
        conn.close()
    return schema, counts


def test_absent_db_yields_no_rows_and_creates_nothing() -> None:
    assert not doctor._pinned_await_checks()
    assert not config.db_path().exists()


def test_armed_source_with_deleted_path_fails_and_mutates_nothing(tmp_path: Path) -> None:
    exe = _stub(tmp_path / "zoho-api.py")
    store = _store()
    gid = _arm(store, _zoho(str(exe)))
    store.conn.close()
    exe.unlink()
    before = _schema_and_counts(config.db_path())
    checks = doctor._pinned_await_checks()
    assert [c.status for c in checks] == [doctor.FAIL]
    assert f"ccc await -d {gid}" in checks[0].detail and "ZOHO_API_BIN" in checks[0].detail
    assert _only(checks).exit_code == 1
    assert _schema_and_counts(config.db_path()) == before


def test_live_writer_rows_in_the_wal_are_seen(tmp_path: Path) -> None:
    exe = _stub(tmp_path / "slack_api.py")
    store = _store()  # stays open: its rows live in the uncheckpointed WAL
    _arm(store, _slack(str(exe)))
    checks = doctor._pinned_await_checks()
    assert [(c.status, c.label) for c in checks] == [(doctor.OK, "armed await sources")]
    assert "1 pinned path(s)" in checks[0].detail
    assert len(store.await_groups_in("armed")) == 1


def test_older_schema_without_await_tables_yields_no_rows() -> None:
    import sqlite3

    conn = sqlite3.connect(config.db_path())
    conn.execute("CREATE TABLE sessions (session_id TEXT)")
    conn.commit()
    conn.close()
    assert not doctor._pinned_await_checks()


def test_blocked_source_in_blocked_group_warns_with_retry_remedy(tmp_path: Path) -> None:
    exe = _stub(tmp_path / "zoho-api.py")
    store = _store()
    gid = _arm(store, _zoho(str(exe)))
    store.conn.execute("UPDATE await_sources SET state = 'blocked'")
    store.conn.execute("UPDATE await_groups SET state = 'blocked'")
    store.conn.commit()
    checks = doctor._pinned_await_checks()
    assert [c.status for c in checks] == [doctor.WARN]
    assert "path usable now" in checks[0].detail and f"ccc await -R {gid}" in checks[0].detail


def test_blocked_source_in_armed_group_warns_disarm_rearm(tmp_path: Path) -> None:
    exe = _stub(tmp_path / "zoho-api.py")
    store = _store()
    gid = _arm(store, _zoho(str(exe)), _slack(str(_stub(tmp_path / "slack_api.py"))))
    store.conn.execute("UPDATE await_sources SET state = 'blocked' WHERE kind = 'zoho-reply'")
    store.conn.commit()
    exe.unlink()
    statuses = {c.label.split(" (")[0]: c for c in doctor._pinned_await_checks()}
    assert statuses["armed await sources"].status == doctor.OK
    blocked = next(c for c in statuses.values() if c.status == doctor.WARN)
    assert "not found" in blocked.detail
    assert "-R` only works on a blocked group" in blocked.detail
    assert f"ccc await -d {gid}" in blocked.detail


def test_fired_group_with_dead_path_is_ignored(tmp_path: Path) -> None:
    exe = _stub(tmp_path / "zoho-api.py")
    store = _store()
    _arm(store, _zoho(str(exe)))
    store.conn.execute("UPDATE await_groups SET state = 'fired'")
    store.conn.commit()
    exe.unlink()
    assert not doctor._pinned_await_checks()


def test_malformed_spec_is_its_own_finding_and_siblings_still_checked(tmp_path: Path) -> None:
    good = _stub(tmp_path / "slack_api.py")
    store = _store()
    _arm(store, _zoho(None), _slack(str(good)))
    _arm(store, _zoho("relative/zoho-api.py"), session_id="s2")
    checks = doctor._pinned_await_checks()
    fails = [c for c in checks if c.status == doctor.FAIL]
    assert len(fails) == 2 and all("invalid pinned path" in c.detail for c in fails)
    assert not any(c.status == doctor.OK for c in checks)  # not "all usable"
