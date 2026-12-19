"""Doctor: the Ghostty terminal section (tp#3396 B5), the spawn fast path and later checks."""

from __future__ import annotations

from pathlib import Path

import pytest
from awaitstub import arm_sources
from doctorstub import _AE, _ITERM, _feat, _statuses, _tcc_db, _which_factory

from command_center import config, doctor, external_deps, hookroutes, install
from command_center.await_store import SourceSpec
from command_center.store import Store

_REAL_AWAIT_DEP_PATH = external_deps.await_dep_path

pytestmark = pytest.mark.usefixtures("doctor_env")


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
    # No TCC.db (the doctor_env default): unknown, informational.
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
    whether ``term_open_cmd`` resolves (its grant is the launcher's ``probe``). Under
    ``ghostty`` a missing command is an informational drive-helper row, never a failure."""
    from command_center import termopen

    monkeypatch.setattr(termopen.shutil, "which", lambda n: f"/opt/bin/{n}" if on_path else None)
    cfg = config.Config(launcher="term-open")
    section = doctor._section_terminal(cfg)
    assert section.title == "Terminal (term-open launch path)"
    expected = doctor.OK if on_path else doctor.FAIL
    assert _statuses(section)["term-open launcher"] == expected
    # Under ``ghostty`` the same command is the drive helper: missing only explains input.
    rows = {c.label: c for c in _ghostty_section().checks}
    helper = rows["Ghostty drive helper"]
    assert helper.status == (doctor.OK if on_path else doctor.NA)
    assert on_path or "launches are not affected" in helper.detail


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
    check = doctor._panel_server_check()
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
def real_await_deps(doctor_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    del doctor_env  # requested only to run first: this undoes its await_dep_path stub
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
    return arm_sources(store, *specs, now=NOW, session_id=session_id)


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
