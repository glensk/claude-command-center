"""`ccc doctor` — read-only sectioned health check.

Covers a fresh machine (nothing wired), per-feature dependency checks keyed off the
config flags, and the exit-code / rendering contract. All external probes (``which``,
launchd, session-continue resolution) are monkeypatched — nothing real is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from doctorstub import _AE, _ITERM, _feat, _statuses, _tcc_db, _which_factory

from command_center import config, doctor, install

pytestmark = pytest.mark.usefixtures("doctor_env")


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
