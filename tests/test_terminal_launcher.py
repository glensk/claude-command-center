"""Launcher selection (iterm vs tmux) and tmux command construction — no real tmux."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from launcherstub import _BOTH_TOOLS, _DENIED, _cfg, _OsaRecorder, _readback, _RunRecorder, _which

from command_center import config, terminal
from command_center.mem_token import TYPED_SNIPPET

# The account-pin prefix every launch command now carries (D8). Under the single-account
# test fixture the account is the default, so the prefix unsets both Claude env vars.
_PIN = "unset CLAUDE_SECURESTORAGE_CONFIG_DIR CLAUDE_CONFIG_DIR; "
# Every ccc launch keeps Claude Code off the tab title and its account dialog
# (accounts.session_env_flags).
_PIN += "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
# A typed claude line also mints its shared-memory token in the shell (tp#1290).
_CLAUDE_PIN = _PIN + TYPED_SNIPPET


@pytest.mark.usefixtures("no_applescript")
def test_launcher_tmux_resume_builds_new_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    rec = _RunRecorder(has_session_rc=0)
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.resume_in_new_tab("/tmp/repo", "abc-123") is True
    new_window = rec.calls[-1]
    assert new_window[:6] == [
        "/usr/bin/tmux",
        "new-window",
        "-P",
        "-F",
        "#{session_name}:#{window_index} #{pane_id}",
        "-t",
    ]
    assert terminal._tmux_session() in new_window
    assert ["-c", "/tmp/repo"] == new_window[7:9]
    assert new_window[-1] == f"{_CLAUDE_PIN}claude --resume abc-123"


@pytest.mark.usefixtures("no_applescript")
def test_launcher_tmux_creates_session_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder(has_session_rc=1)  # no `ai` session yet
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.resume_in_new_tab("/tmp/repo", "abc") is True
    verbs = [call[1] for call in rec.calls]
    assert verbs == ["has-session", "new-session", "new-window"]
    assert rec.calls[1][:4] == ["/usr/bin/tmux", "new-session", "-d", "-s"]


@pytest.mark.usefixtures("no_applescript")
def test_iterm_missing_osascript_falls_back_to_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(
        terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux", "osascript": None})
    )
    rec = _RunRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.resume_in_new_tab("/tmp/repo", "abc") is True
    assert rec.calls[-1][1] == "new-window"


def test_default_iterm_path_unchanged_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    seen: list[str] = []

    def fake_iterm(command: str) -> bool:
        seen.append(command)
        return True

    monkeypatch.setattr(terminal, "_iterm", fake_iterm)
    monkeypatch.setattr(
        terminal.subprocess, "run", lambda *a, **k: pytest.fail("tmux must not be used")
    )

    assert terminal.resume_in_new_tab("/tmp/re po", "abc") is True
    assert seen == [f"{_CLAUDE_PIN}cd '/tmp/re po' && claude --resume abc"]


@pytest.mark.usefixtures("no_applescript")
def test_tmux_missing_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": None}))

    assert terminal.resume_in_new_tab("/tmp/repo", "abc") is False


@pytest.mark.usefixtures("no_applescript")
def test_start_job_tmux_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.start_job_in_new_tab("deadbeef") is True
    assert rec.calls[-1][-1] == "ccc start-job deadbeef"
    assert "-c" not in rec.calls[-1]


@pytest.mark.usefixtures("no_applescript")
def test_resume_halted_tmux_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert (
        terminal.resume_halted_in_new_tab(str(tmp_path), "abc", "/x/claude-session-continue.py")
        is True
    )
    assert rec.calls[-1][-1] == f"{_PIN}/x/claude-session-continue.py abc now"
    assert ["-c", str(tmp_path)] == rec.calls[-1][7:9]


# --------------------------- rung reporting (tp#90) --------------------------- #
def test_open_tab_reports_the_rung_that_landed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "_iterm", lambda _c: False)
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda _c: False)
    monkeypatch.setattr(terminal, "_tmux_window", lambda _c, cwd=None: True)
    assert terminal._open_tab("x", tmux_fallback=True) == terminal.LAUNCHER_TMUX
    assert terminal._open_tab("x", tmux_fallback=False) == ""  # resume paths never tmux
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda _c: True)
    assert terminal._open_tab("x", tmux_fallback=False) == terminal.LAUNCHER_ITERM_API
    monkeypatch.setattr(terminal, "_iterm", lambda _c: True)
    assert terminal._open_tab("x", tmux_fallback=False) == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert terminal.TAB_LAUNCHERS == {"iterm_applescript", "iterm_api", "ghostty", "term-open"}
    assert terminal.LAUNCHERS == terminal.TAB_LAUNCHERS | {"tmux"}


def test_start_job_launch_names_the_rung_and_the_bool_twin_agrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    seen: list[str] = []

    def fake_iterm(command: str) -> bool:
        seen.append(command)
        return False

    monkeypatch.setattr(terminal, "_iterm", fake_iterm)
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda _c: False)
    monkeypatch.setattr(terminal.subprocess, "run", _RunRecorder())

    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_TMUX
    assert seen == ["ccc start-job deadbeef"]
    assert terminal.start_job_in_new_tab("deadbeef") is True
    assert terminal.start_job_launch("deadbeef", force=True, auto=True) == terminal.LAUNCHER_TMUX
    assert seen[-1] == "ccc start-job --force --auto deadbeef"


@pytest.mark.usefixtures("no_applescript")
def test_start_job_launch_no_grant_appends_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tp#1528: the launch toggle's ``no_grant`` reaches the tab's start-job argv."""
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.start_job_launch("deadbeef", force=True, no_grant=True)
    assert rec.calls[-1][-1] == "ccc start-job --force --no-grant deadbeef"
    assert terminal.start_job_in_new_tab("deadbeef", force=True, no_grant=True) is True
    assert rec.calls[-1][-1] == "ccc start-job --force --no-grant deadbeef"
    assert terminal.start_job_in_new_tab("deadbeef", no_grant=True, gate=True) is True
    assert rec.calls[-1][-1] == "ccc start-job --no-grant --gate deadbeef"


def test_api_rung_never_connects_unless_iterm_auth_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale-cookie regression (tp#90).

    With ITERM2_COOKIE/KEY inherited, the ``iterm2`` package would 401 and force a fresh
    AppleScript cookie request with NO timeout — the exact hang the ladder must never
    reach. So the rung must not even connect unless iTerm2's auth-disable switch is set.
    """
    import sys
    import types

    monkeypatch.setenv("ITERM2_COOKIE", "stale")
    monkeypatch.setenv("ITERM2_KEY", "stale")
    connects: list[int] = []

    class _Conn:
        @staticmethod
        async def async_create() -> None:
            connects.append(1)
            raise RuntimeError("401 — with auth disabled the package raises at once, no re-auth")

    fake_auth = types.ModuleType("iterm2.auth")
    fake_auth.applescript_auth_disabled = lambda: False  # type: ignore[attr-defined]
    fake = types.ModuleType("iterm2")
    fake.Connection = _Conn  # type: ignore[attr-defined]
    fake.auth = fake_auth  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "iterm2", fake)
    monkeypatch.setitem(sys.modules, "iterm2.auth", fake_auth)

    assert terminal._iterm_api_tab("echo x") is False
    assert not connects  # gated BEFORE any connection attempt

    fake_auth.applescript_auth_disabled = lambda: True  # type: ignore[attr-defined]
    assert terminal._iterm_api_tab("echo x") is False  # connect fails fast → False, no hang
    assert connects == [1]


def test_send_text_pre_checks_the_grant_with_a_bounded_apple_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prompt injection has no AppleScript rung ahead of it: a 5 s version query stands in."""
    monkeypatch.setattr(terminal, "_iterm_api_auth_is_tcc_free", lambda: False)
    scripts: list[tuple[str, float]] = []

    def fake_osascript(script: str, timeout: float = 10) -> None:
        scripts.append((script, timeout))
        # denied / pending prompt / no osascript: yields nothing

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    monkeypatch.setattr(
        terminal.subprocess, "run", lambda *a, **k: pytest.fail("must not reach the API connect")
    )
    assert terminal.send_text_to_session("w0t0p0:ABC", "hello") is False
    assert scripts == [('tell application "iTerm2" to version', 5)]


def test_degraded_launch_warning_only_on_a_mac_set_to_iterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal.sys, "platform", "darwin")
    warning = terminal.degraded_launch_warning(terminal.LAUNCHER_TMUX)
    assert warning.startswith("warning:") and "tmux attach -t" in warning
    assert terminal.degraded_launch_warning(terminal.LAUNCHER_ITERM_APPLESCRIPT) == ""
    assert terminal.degraded_launch_warning("") == ""
    # Linux: the default "iterm" config auto-falls to tmux — intended, silent.
    monkeypatch.setattr(terminal.sys, "platform", "linux")
    assert terminal.degraded_launch_warning(terminal.LAUNCHER_TMUX) == ""
    # A Mac configured for tmux: intended, silent.
    monkeypatch.setattr(terminal.sys, "platform", "darwin")
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    assert terminal.degraded_launch_warning(terminal.LAUNCHER_TMUX) == ""
    # A Mac without osascript: automatic tmux mode — intended, silent.
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(
        terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux", "osascript": None})
    )
    assert terminal.degraded_launch_warning(terminal.LAUNCHER_TMUX) == ""


def test_probe_launch_prints_only_a_framed_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    import shlex

    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    seen: list[str] = []

    def fake_iterm(command: str) -> bool:
        seen.append(command)
        return True

    monkeypatch.setattr(terminal, "_iterm", fake_iterm)
    marker, launcher = terminal.probe_launch()
    assert launcher == terminal.LAUNCHER_ITERM_APPLESCRIPT
    prefix, nonce = marker.split(" ")
    assert prefix == terminal.PROBE_MARKER_PREFIX and len(nonce) == 12
    assert seen == [f"printf '%s\\n' {shlex.quote(marker)}"]  # nothing but the marker
    # tmux mode: a window that closes itself, reported as tmux.
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.subprocess, "run", _RunRecorder())
    assert terminal.probe_launch()[1] == terminal.LAUNCHER_TMUX


# ------------- the AppleScript tab is pinned, not focus-relative (tp#312) ------------- #
def test_iterm_writes_to_the_session_it_created_not_the_focused_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tab/window that gains focus between `create tab` and `write text` must not get the line."""
    scripts: list[str] = []

    def fake_osascript(script: str, _timeout: float = 10) -> str | None:
        scripts.append(script)
        return ""

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal._iterm("cd '/tmp/re po' && claude") is True
    script = scripts[0]
    assert "set newSession to current session of (create window with default profile)" in script
    assert "set newSession to current session of (create tab with default profile)" in script
    assert "tell newSession to write text \"cd '/tmp/re po' && claude\"" in script
    # iTerm2 resolves these at write time — no launch may address a session that way.
    for phrase in ("current session of current window", "current session of current tab"):
        assert phrase not in script
    # The pin is taken before anything is typed, and only then written to.
    assert script.index("create tab with default profile") < script.index("write text")
    # A session that vanished anyway fails loudly (osascript exit 1) → the next launcher rung.
    monkeypatch.setattr(terminal, "_osascript", lambda _s, _timeout=10: None)
    assert terminal._iterm("echo x") is False


def test_iterm_pinned_write_keeps_the_applescript_escaping(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts: list[str] = []

    def mock_osascript(s: str, _timeout: int = 10) -> str:
        scripts.append(s)
        return ""

    monkeypatch.setattr(terminal, "_osascript", mock_osascript)
    assert terminal._iterm('echo "a\\b"') is True
    assert r'tell newSession to write text "echo \"a\\b\""' in scripts[0]


# ---------------- longer fixed tab-launch timeout (tp#2449 B3a) ---------------- #
class _KwRecorder:
    """Record ``(argv, timeout)`` of every subprocess.run; every command succeeds."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Any]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), kwargs.get("timeout")))
        return subprocess.CompletedProcess(args, 0, stdout="true", stderr="")


@pytest.fixture(name="kw_run")
def _kw_run(monkeypatch: pytest.MonkeyPatch) -> _KwRecorder:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.delenv(terminal.LAUNCH_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(terminal, "_LAUNCH_TIMEOUT_WARNED", set())
    rec = _KwRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)
    return rec


def test_launch_timeout_reaches_the_applescript_launch_call(kw_run: _KwRecorder) -> None:
    assert terminal.LAUNCH_TIMEOUT_S == 30
    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert [(argv[0], timeout) for argv, timeout in kw_run.calls] == [("osascript", 30)]
    # continue-session's clamp travels as a keyword and replaces the bound.
    launched = terminal.start_job_launch("deadbeef", timeout=12.5)
    assert launched == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert kw_run.calls[-1][1] == 12.5


def test_launch_timeout_env_override(
    kw_run: _KwRecorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, " 45 ")
    assert terminal.launch_timeout() == 45
    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert kw_run.calls[-1][1] == 45
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, "1")
    assert terminal.launch_timeout() == 1  # the minimum is accepted
    assert not capsys.readouterr().err


@pytest.mark.parametrize("bad", ["0", "-3", "abc", "2.5"])
def test_launch_timeout_bad_env_value_defaults_with_one_warning(
    kw_run: _KwRecorder,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad: str,
) -> None:
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, bad)
    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert [timeout for _argv, timeout in kw_run.calls] == [30, 30]
    err = capsys.readouterr().err
    assert err.count("warning:") == 1  # once, not per launch
    assert terminal.LAUNCH_TIMEOUT_ENV in err and "default 30" in err


def test_non_launch_osascript_callers_keep_their_timeouts(
    kw_run: _KwRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, "45")
    assert terminal.focus_tty("/dev/ttys001") is True
    assert terminal._iterm_reachable_by_apple_event() is True
    assert [timeout for _argv, timeout in kw_run.calls] == [10, 5]


def test_tmux_launch_rung_keeps_its_bounded_calls(
    kw_run: _KwRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tmux rung stays at 5 s per call so the whole ladder fits the budget."""
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, "45")
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    assert terminal.start_job_launch("deadbeef") == terminal.LAUNCHER_TMUX
    assert terminal.TMUX_LAUNCH_TIMEOUT_S == 5
    assert [timeout for _argv, timeout in kw_run.calls] == [5, 5]  # has-session, new-window


def test_ghostty_confirmed(monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]) -> None:
    osa = _OsaRecorder((0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    launcher = terminal._open_tab("x", tmux_fallback=True)
    assert launcher == terminal.LAUNCHER_GHOSTTY
    assert not terminal.launch_uncertain(launcher)
    assert getattr(launcher, "terminal_id", "") == "T-1"
    assert ghostty_cfg == []
    assert terminal.describe_launcher(launcher) == "in a new Ghostty tab"
    assert osa.calls[0][0] == terminal._APPLESCRIPT_GHOSTTY_TAB


def test_ghostty_refused_falls_to_tmux_only_when_permitted(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    osa = _OsaRecorder((1, "", _DENIED), (1, "", _DENIED))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    result = terminal._ghostty("x")
    assert result.outcome == terminal.TAB_REFUSED and "-1743" in result.detail
    assert terminal._open_tab("x", tmux_fallback=True) == terminal.LAUNCHER_TMUX
    assert ghostty_cfg == ["x"]
    # tab-only (no tmux permitted): nothing launched.
    monkeypatch.setattr(terminal, "_osascript_detailed", _OsaRecorder((1, "", _DENIED)))
    assert terminal._open_tab("x", tmux_fallback=False) == ""
    assert ghostty_cfg == ["x"]


def test_ghostty_force_refuse_seam_sends_no_apple_event(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    osa = _OsaRecorder((0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    monkeypatch.setenv(terminal.GHOSTTY_FORCE_REFUSE_ENV, "1")
    result = terminal._ghostty("x")
    assert result.outcome == terminal.TAB_REFUSED and "test seam" in result.detail
    assert terminal._open_tab("x", tmux_fallback=False) == ""
    assert not osa.calls and not ghostty_cfg
    monkeypatch.setenv(terminal.GHOSTTY_FORCE_REFUSE_ENV, "0")  # only "1" arms it
    assert terminal._ghostty("x").outcome == terminal.TAB_CONFIRMED


def test_ghostty_missing_osascript_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal.shutil, "which", _which({"osascript": None}))
    assert terminal._ghostty("x").outcome == terminal.TAB_REFUSED


@pytest.mark.parametrize(
    "result",
    [
        (None, "", "osascript timed out after 30 s"),  # timeout: the event may still land
        (1, "", "0:9: execution error: created:Can't get tab. (-1728)"),  # post-create error
        (1, "", "0:9: execution error: Ghostty got an error: AppleEvent timed out. (-1712)"),
        (0, _readback(selected="false"), ""),  # readback: not selected
        (0, _readback(term=""), ""),  # readback: no terminal id
        (0, "garbage\n", ""),
    ],
)
def test_ghostty_uncertain_never_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    ghostty_cfg: list[str],
    result: tuple[int | None, str, str],
) -> None:
    monkeypatch.setattr(terminal, "_osascript_detailed", _OsaRecorder(result))
    assert terminal._ghostty("x").outcome == terminal.TAB_UNCERTAIN
    monkeypatch.setattr(terminal, "_osascript_detailed", _OsaRecorder(result))
    launcher = terminal._open_tab("x", tmux_fallback=True)
    assert launcher == terminal.LAUNCHER_GHOSTTY
    assert terminal.launch_uncertain(launcher)
    assert "not confirmed" in terminal.describe_launcher(launcher)
    assert ghostty_cfg == []  # tmux NOT called: the tab may exist


def test_ghostty_script_has_the_zero_windows_branch() -> None:
    script = terminal._APPLESCRIPT_GHOSTTY_TAB
    branch = script.index("if (count of windows) > 0 then")
    in_front = script.index("new tab in targetWindow with configuration cfg")
    new_window = script.index("set targetWindow to new window with configuration cfg")
    selected = script.index("set newTab to selected tab of targetWindow")
    assert branch < in_front < new_window < selected < script.index("select tab newTab")
    assert script.index("select tab newTab") < script.index("activate window targetWindow")
    assert f'tell application id "{terminal.GHOSTTY_BUNDLE_ID}"' in script


def test_ghostty_background_script_never_takes_the_focus() -> None:
    """The background open: a new window only, no select/activate, the prior focus restored."""
    script = terminal._APPLESCRIPT_GHOSTTY_BACKGROUND
    assert "set targetWindow to new window with configuration cfg" in script
    assert "new tab in" not in script
    for verb in ("select tab", "activate window", "\n        activate\n"):
        assert verb not in script
    prior = script.index("set prevTerm to focused terminal of selected tab of front window")
    created = script.index("new window with configuration cfg")
    assert prior < created < script.index("focus prevTerm")
    assert f'tell application id "{terminal.GHOSTTY_BUNDLE_ID}"' in script


@pytest.mark.parametrize(
    ("env", "front", "restored"),
    [
        ("1", ["com.example.editor", terminal.GHOSTTY_BUNDLE_ID, "com.example.editor"], True),
        ("1", [terminal.GHOSTTY_BUNDLE_ID, terminal.GHOSTTY_BUNDLE_ID], False),
        ("", [], False),
        ("0", [], False),
    ],
)
def test_ghostty_background_env_selects_the_background_open(
    monkeypatch: pytest.MonkeyPatch, env: str, front: list[str], restored: bool
) -> None:
    """``TERM_OPEN_BACKGROUND=1`` runs the background script and hands the front back to
    the app that had it (never when Ghostty itself was in front); unset/other values keep
    the default front-window tab."""
    background = env == "1"
    readback = (
        "created:tab-1\x1fT-1\x1ftrue\x1fT-PREV\x1fT-PREV\x1frefocused\n"
        if background
        else _readback()
    )
    osa = _OsaRecorder((0, readback, ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    monkeypatch.setenv(terminal.TERM_OPEN_BACKGROUND_ENV, env)
    fronts = list(front)
    monkeypatch.setattr(terminal, "frontmost_bundle_id", lambda: fronts.pop(0))
    activated: list[str] = []

    def _activate(bundle: str) -> bool:
        activated.append(bundle)
        return True

    monkeypatch.setattr(terminal, "_activate_bundle", _activate)
    result = terminal._ghostty("x")
    assert result.outcome == terminal.TAB_CONFIRMED and result.terminal_id == "T-1"
    expected = (
        terminal._APPLESCRIPT_GHOSTTY_BACKGROUND
        if background
        else (terminal._APPLESCRIPT_GHOSTTY_TAB)
    )
    assert osa.calls[0][0] == expected
    assert not fronts  # every scripted front-app read was consumed, no more
    assert activated == (["com.example.editor"] if restored else [])
    if background:
        assert result.focus["focus_before"] == result.focus["focus_after"] == "T-PREV"
        assert result.focus["front_app_after"] == front[-1]
        assert ("front_app_restored" in result.focus) is restored
    else:
        assert not result.focus


def test_ghostty_passes_command_cwd_env_as_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    osa = _OsaRecorder((0, _readback(), ""), (0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    command = """ccc start-job 'it'"'"'s' "a b" ; echo $HOME"""
    cwd = "/tmp/dir with 'q' \"space\""
    env = ("CCC_HOME=/tmp/x y", 'PATH=/a "b":/c')
    assert terminal._ghostty(command, cwd=cwd, env=env).outcome == terminal.TAB_CONFIRMED
    script, _timeout, args = osa.calls[0]
    assert args == (command, cwd, *env)  # verbatim, quotes and spaces intact
    assert script == terminal._APPLESCRIPT_GHOSTTY_TAB
    for text in (command, cwd, *env, "start-job", "CCC_HOME"):
        assert text not in script
    # No cwd/env: the cwd item is still present (empty) so argv positions never shift.
    terminal._ghostty("x")
    assert osa.calls[1][2] == ("x", "")


def test_ghostty_timeout_is_threaded(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    del ghostty_cfg
    osa = _OsaRecorder(*[(0, _readback(), "")] * 4)
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, "45")
    terminal._open_tab("x", tmux_fallback=False)
    terminal._open_tab("x", tmux_fallback=False, tab_timeout=7)
    terminal._open_tab("x", tmux_fallback=False, iterm_timeout=9)  # legacy alias
    terminal._ghostty("x", timeout=3)
    assert [timeout for _s, timeout, _a in osa.calls] == [45, 7, 9, 3]


def test_open_tab_backend_override_keeps_iterm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal, "_iterm", lambda _c: True)
    monkeypatch.setattr(
        terminal, "_osascript_detailed", lambda *_a, **_k: pytest.fail("Ghostty must not run")
    )
    assert terminal._open_tab("x", tmux_fallback=False, backend="iterm") == (
        terminal.LAUNCHER_ITERM_APPLESCRIPT
    )


@pytest.mark.parametrize("backend", ["iterm", "ghostty"])
def test_start_line_tab_quotes_the_command_and_never_uses_tmux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, backend: str
) -> None:
    """A folder with a space or a removed folder must not break the shown start line, and a
    refused tab must not turn into a hidden tmux window."""
    seen: list[str] = []
    landed = [True]

    def iterm(command: str) -> bool:
        assert backend == "iterm"
        seen.append(command)
        return landed[0]

    def ghostty(command: str, **_kwargs: Any) -> terminal.TabResult:
        assert backend == "ghostty"
        seen.append(command)
        return terminal.TabResult(terminal.TAB_CONFIRMED if landed[0] else terminal.TAB_REFUSED)

    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal, "_iterm", iterm)
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda _c: False)
    monkeypatch.setattr(terminal, "_ghostty", ghostty)
    monkeypatch.setattr(terminal, "_tmux_window", lambda *_a, **_k: pytest.fail("no tmux"))
    monkeypatch.setenv("HOME", str(tmp_path / "home dir"))
    folder = tmp_path / "re po"
    folder.mkdir()
    shown = "ccc continue-session status 't 1;x' -l"

    assert terminal.start_line_tab(str(folder), "t 1;x", backend) == (
        terminal.LAUNCHER_ITERM_APPLESCRIPT if backend == "iterm" else terminal.LAUNCHER_GHOSTTY
    )
    assert seen[-1] == f"cd '{folder}' && {shown}"
    landed[0] = False
    assert terminal.start_line_tab(str(tmp_path / "gone"), "t 1;x", backend) == ""
    assert seen[-1] == f"cd '{tmp_path / 'home dir'}' && {shown}"


def test_ghostty_launcher_membership_and_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    assert terminal.LAUNCHER_GHOSTTY == "ghostty"
    assert terminal.LAUNCHER_GHOSTTY in terminal.LAUNCHERS
    assert terminal.LAUNCHER_GHOSTTY in terminal.TAB_LAUNCHERS
    assert terminal.GHOSTTY_BUNDLE_ID == "com.mitchellh.ghostty"
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal.sys, "platform", "darwin")
    warning = terminal.degraded_launch_warning(terminal.LAUNCHER_TMUX)
    assert "Ghostty" in warning and "ccc terminal-probe -j" in warning
    assert terminal.degraded_launch_warning(terminal.LAUNCHER_GHOSTTY) == ""


def test_ghostty_helpers_pass_ids_as_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    osa = _OsaRecorder((0, "T-9\n", ""), (0, "true\n", ""), (0, "true\n", ""), (0, "\n", ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert terminal.ghostty_terminal_for_tty("/dev/ttys007") == "T-9"
    assert terminal.focus_ghostty_tty("/dev/ttys007") is True
    assert terminal.close_ghostty_terminal("T-9") is True
    assert terminal.close_ghostty_terminal("T-gone") is False
    assert [args for _s, _t, args in osa.calls] == [
        ("/dev/ttys007", "id"),
        ("/dev/ttys007", "focus"),
        ("T-9",),
        ("T-gone",),
    ]
    assert "close tab" not in terminal._APPLESCRIPT_GHOSTTY_CLOSE
    # A focus must activate the APP, not only its window: from Safari (f+j) `activate
    # window` alone left Ghostty behind (2026-12-18).
    for script in (terminal._APPLESCRIPT_GHOSTTY_TTY, terminal._APPLESCRIPT_GHOSTTY_FIND):
        lines = [line.strip() for line in script.splitlines()]
        assert lines[lines.index("activate window theWindow") + 1] == "activate"
    assert terminal.close_ghostty_terminal("") is False
    assert terminal.focus_ghostty_tty("") is False
    assert len(osa.calls) == 4


def test_ghostty_terminals_on_tty_tells_none_ambiguous_and_failed_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tp#3396 B9: every id on a tty; ``()`` for none or Ghostty not running (never
    launched: the ``is running`` check precedes the ``tell``); ``None`` when it failed."""
    osa = _OsaRecorder(
        (0, "ok\nT-1\n", ""),
        (0, "ok\nT-1\nT-2\n", ""),
        (0, "ok\n", ""),
        (0, "not-running\n", ""),
        (1, "", "execution error: Not authorized to send Apple events (-1743)"),
        (0, "garbage\n", ""),
    )
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") == ("T-1",)
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") == ("T-1", "T-2")
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") == ()
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") == ()
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") is None
    assert terminal.ghostty_terminals_on_tty("/dev/ttys007") is None
    assert terminal.ghostty_terminals_on_tty("") == ()
    assert [args for _s, _t, args in osa.calls] == [("/dev/ttys007",)] * 6
    script = terminal._APPLESCRIPT_GHOSTTY_TTY_IDS
    assert script.index("is not running") < script.index("tell application")


def test_close_terminal_tries_pane_then_iterm_then_ghostty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tp#3396 B9: ``cli._close_terminal`` closes the Ghostty terminal only without a
    tmux pane or iTerm id, and only that one terminal."""
    from command_center import cli

    calls: list[tuple[str, str]] = []

    def _iterm(target: str) -> str:
        calls.append(("iterm", target))
        return "tab"

    def _ghostty(terminal_id: str) -> bool:
        calls.append(("ghostty", terminal_id))
        return True

    monkeypatch.setattr(terminal, "close_iterm_session", _iterm)
    monkeypatch.setattr(terminal, "close_ghostty_terminal", _ghostty)
    assert cli._close_terminal("", "w0t0p0:X", ghostty="G-1") is True
    assert cli._close_terminal("", "", ghostty="G-1") is True
    assert cli._close_terminal("", "") is False
    assert calls == [("iterm", "w0t0p0:X"), ("ghostty", "G-1")]


def test_ghostty_probe_pane_closes_only_its_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    osa = _OsaRecorder((0, _readback(term="T-probe"), ""), (0, "true\n", ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    launcher, terminal_id, closed = terminal.ghostty_probe_pane(timeout=4)
    assert (launcher, terminal_id, closed) == ("ghostty", "T-probe", True)
    assert not terminal.launch_uncertain(launcher)
    assert len(osa.calls) == 2
    tab_script, timeout, tab_args = osa.calls[0]
    close_script, _t, close_args = osa.calls[1]
    assert tab_script == terminal._APPLESCRIPT_GHOSTTY_TAB and timeout == 4
    assert tab_args[0].startswith("printf '%s\\n' ") and terminal.PROBE_MARKER_PREFIX in tab_args[0]
    assert close_script == terminal._APPLESCRIPT_GHOSTTY_CLOSE and close_args == ("T-probe",)
    # Refused: nothing opened, nothing closed.
    osa = _OsaRecorder((1, "", _DENIED))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert terminal.ghostty_probe_pane() == ("", "", False)
    assert len(osa.calls) == 1
