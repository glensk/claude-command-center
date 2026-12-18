"""Launcher selection (iterm vs tmux) and tmux command construction — no real tmux."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from command_center import config, terminal
from command_center.mem_token import TYPED_SNIPPET

# The real ancestry walk, captured before the autouse conftest fixture blanks it.
_GUI_APP_IN_ANCESTRY = terminal.gui_app_in_ancestry

_BOTH_TOOLS: dict[str, str | None] = {
    "tmux": "/usr/bin/tmux",
    "osascript": "/usr/bin/osascript",
}

# The account-pin prefix every launch command now carries (D8). Under the single-account
# test fixture the account is the default, so the prefix unsets both Claude env vars.
_PIN = "unset CLAUDE_SECURESTORAGE_CONFIG_DIR CLAUDE_CONFIG_DIR; "
# Every ccc launch keeps Claude Code off the tab title (accounts.session_env_flags).
_PIN += "export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
# A typed claude line also mints its shared-memory token in the shell (tp#1290).
_CLAUDE_PIN = _PIN + TYPED_SNIPPET


def _cfg(launcher: str) -> config.Config:
    return config.Config(launcher=launcher)


def _which(mapping: dict[str, str | None]) -> Any:
    return lambda name: mapping.get(name)


class _RunRecorder:
    """Record subprocess.run argv lists; scripted has-session return codes."""

    def __init__(self, has_session_rc: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.has_session_rc = has_session_rc

    def __call__(self, args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(args))
        rc = self.has_session_rc if args[1:2] == ["has-session"] else 0
        return subprocess.CompletedProcess(args, rc)


@pytest.fixture(name="no_applescript")
def _no_applescript(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the AppleScript path is ever taken."""

    def boom(_command: str) -> bool:
        raise AssertionError("AppleScript path must not be used")

    monkeypatch.setattr(terminal, "_iterm", boom)
    monkeypatch.setattr(terminal, "_iterm_api_tab", boom)
    assert not hasattr(terminal, "_terminal_app")  # Terminal.app fallback is gone for good


def test_launcher_tmux_resume_builds_new_window(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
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


def test_launcher_tmux_creates_session_when_absent(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder(has_session_rc=1)  # no `ai` session yet
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.resume_in_new_tab("/tmp/repo", "abc") is True
    verbs = [call[1] for call in rec.calls]
    assert verbs == ["has-session", "new-session", "new-window"]
    assert rec.calls[1][:4] == ["/usr/bin/tmux", "new-session", "-d", "-s"]


def test_iterm_missing_osascript_falls_back_to_tmux(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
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


def test_tmux_missing_returns_false(monkeypatch: pytest.MonkeyPatch, no_applescript: None) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": None}))

    assert terminal.resume_in_new_tab("/tmp/repo", "abc") is False


def test_start_job_tmux_command(monkeypatch: pytest.MonkeyPatch, no_applescript: None) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    rec = _RunRecorder()
    monkeypatch.setattr(terminal.subprocess, "run", rec)

    assert terminal.start_job_in_new_tab("deadbeef") is True
    assert rec.calls[-1][-1] == "ccc start-job deadbeef"
    assert "-c" not in rec.calls[-1]


def test_resume_halted_tmux_command(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None, tmp_path: Any
) -> None:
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


def test_start_job_launch_no_grant_appends_the_flag(
    monkeypatch: pytest.MonkeyPatch,
    no_applescript: None,  # pylint: disable=unused-argument  # the fixture's side effect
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
    assert connects == []  # gated BEFORE any connection attempt

    fake_auth.applescript_auth_disabled = lambda: True  # type: ignore[attr-defined]
    assert terminal._iterm_api_tab("echo x") is False  # connect fails fast → False, no hang
    assert connects == [1]


def test_send_text_pre_checks_the_grant_with_a_bounded_apple_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prompt injection has no AppleScript rung ahead of it: a 5 s version query stands in."""
    monkeypatch.setattr(terminal, "_iterm_api_auth_is_tcc_free", lambda: False)
    scripts: list[tuple[str, float]] = []

    def fake_osascript(script: str, timeout: float = 10) -> str | None:
        scripts.append((script, timeout))
        return None  # denied / pending prompt / no osascript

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


# ------------------------- Ghostty runner (tp#3396 B1) ------------------------- #
_DENIED = "0:42: execution error: Not authorized to send Apple events to Ghostty. (-1743)"


class _OsaRecorder:
    """Stand-in for ``_osascript_detailed``: records each call, replays scripted results."""

    def __init__(self, *results: tuple[int | None, str, str]) -> None:
        self.calls: list[tuple[str, float, tuple[str, ...]]] = []
        self.results = list(results)

    def __call__(
        self, script: str, timeout: float = 10, args: Any = ()
    ) -> tuple[int | None, str, str]:
        self.calls.append((script, timeout, tuple(args)))
        return self.results.pop(0) if self.results else (0, "", "")


def _readback(tab: str = "tab-1", term: str = "T-1", selected: str = "true") -> str:
    return f"created:{tab}\x1f{term}\x1f{selected}\n"


@pytest.fixture(name="ghostty_cfg")
def _ghostty_cfg(monkeypatch: pytest.MonkeyPatch, no_applescript: None) -> list[str]:
    """Config ``launcher = "ghostty"``; iTerm rungs forbidden; tmux calls recorded."""
    del no_applescript
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    tmux_calls: list[str] = []

    def tmux(command: str, cwd: str | None = None) -> bool:
        del cwd
        tmux_calls.append(command)
        return True

    monkeypatch.setattr(terminal, "_tmux_window", tmux)
    return tmux_calls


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


# ------------------- backend resolution + surface env (tp#3396 B2) ------------------- #
def test_config_launcher_ghostty_round_trips() -> None:
    assert config.DEFAULTS["launcher"] == "iterm"
    assert config.set_config_key("launcher", "ghostty") == "ghostty"
    config.invalidate_config_cache()
    assert config.load_config().launcher == "ghostty"
    assert config.unset_config_key("launcher") == "iterm"
    config.invalidate_config_cache()
    assert config.load_config().launcher == "iterm"


_B = terminal.Backend
_NO_OSA = terminal.REASON_NO_OSASCRIPT
_TMUX_MODE = terminal.REASON_TMUX_MODE


@pytest.mark.parametrize(
    ("launcher", "osascript", "allow_tmux", "expected"),
    [
        ("iterm", True, True, _B("iterm")),
        ("iterm", True, False, _B("iterm")),
        ("ghostty", True, True, _B("ghostty")),
        ("ghostty", True, False, _B("ghostty")),
        (" Ghostty ", True, False, _B("ghostty")),  # normalized
        ("tmux", True, True, _B("tmux")),
        ("tmux", True, False, _B("tmux", available=False, reason=_TMUX_MODE)),
        ("kitty", True, True, _B("iterm")),  # unknown → iterm
        ("kitty", True, False, _B("iterm")),
        ("iterm", False, True, _B("tmux", reason=_NO_OSA)),  # the Linux tmux route
        ("iterm", False, False, _B("iterm", available=False, reason=_NO_OSA)),
        ("ghostty", False, True, _B("tmux", reason=_NO_OSA)),
        ("ghostty", False, False, _B("ghostty", available=False, reason=_NO_OSA)),
        ("tmux", False, True, _B("tmux")),
        ("tmux", False, False, _B("tmux", available=False, reason=_TMUX_MODE)),
        ("kitty", False, True, _B("tmux", reason=_NO_OSA)),
        ("kitty", False, False, _B("iterm", available=False, reason=_NO_OSA)),
    ],
)
def test_resolve_backend(
    monkeypatch: pytest.MonkeyPatch,
    launcher: str,
    osascript: bool,
    allow_tmux: bool,
    expected: terminal.Backend,
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg(launcher))
    tools = {"tmux": "/usr/bin/tmux", "osascript": "/usr/bin/osascript" if osascript else None}
    monkeypatch.setattr(terminal.shutil, "which", _which(tools))
    monkeypatch.setattr(terminal, "_LAUNCHER_WARNED", set())
    assert terminal.resolve_backend(allow_tmux=allow_tmux) == expected
    # The compat wrapper is the tmux-permitting resolution's name.
    assert terminal._launcher_mode() == terminal.resolve_backend(allow_tmux=True).name


def test_unknown_launcher_warns_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("kitty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal, "_LAUNCHER_WARNED", set())
    assert terminal.resolve_backend(allow_tmux=True).name == "iterm"
    assert terminal.resolve_backend(allow_tmux=False).name == "iterm"
    err = capsys.readouterr().err
    assert err.count("unknown launcher 'kitty'") == 1 and "using iterm" in err


def test_pinned_backend_refuses_a_non_gui_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    assert terminal.pinned_backend("ghostty") == _B("ghostty")
    with pytest.raises(ValueError):
        terminal.pinned_backend("tmux")


def test_surface_env_carries_the_store_root_and_the_entry_point_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    home = tmp_path / "other ccc home"
    monkeypatch.setenv("CCC_HOME", str(home))  # a non-default CCC_HOME propagates
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(terminal.shutil, "which", _which({"ccc": "/opt/tools/bin/ccc"}))
    env = terminal.surface_env()
    assert env == (f"CCC_HOME={home}", "PATH=/opt/tools/bin:/usr/bin:/bin")
    assert env[0] == f"CCC_HOME={config.ccc_home()}"
    # No ccc on PATH: the running entry point's directory.
    monkeypatch.setattr(terminal.shutil, "which", _which({}))
    monkeypatch.setattr(terminal.sys, "argv", ["/venv/bin/ccc", "open-job"])
    assert terminal.surface_env()[1] == "PATH=/venv/bin:/usr/bin:/bin"
    # Default CCC_HOME (unset): the claude home.
    monkeypatch.delenv("CCC_HOME")
    assert terminal.surface_env()[0] == f"CCC_HOME={config.claude_home()}"


def _record_open_tab(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def fake(command: str, **knobs: Any) -> str:
        seen.append({"command": command, **knobs})
        return terminal.LAUNCHER_GHOSTTY

    monkeypatch.setattr(terminal, "_open_tab", fake)
    return seen


def test_every_named_surface_threads_the_surface_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal, "surface_env", lambda: ("CCC_HOME=/s", "PATH=/e:/p"))
    seen = _record_open_tab(monkeypatch)
    assert terminal.start_job_launch("j1")
    assert terminal.resume_in_new_tab(str(tmp_path), "s1")
    assert terminal.resume_halted_in_new_tab(str(tmp_path), "s2", "/x/continue.py")
    assert terminal.fire_attached_in_new_tab("s3")
    assert terminal.fire_await_in_new_tab(7, "tok")
    assert terminal.probe_launch()[1] == terminal.LAUNCHER_GHOSTTY
    assert terminal.launch_ccc_tab()
    assert len(seen) == 7
    assert all(call["env"] == ("CCC_HOME=/s", "PATH=/e:/p") for call in seen)
    assert seen[0]["backend"] == "ghostty" and seen[0]["tmux_fallback"] is True


def test_surface_env_reaches_the_ghostty_surface(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str], tmp_path: Any
) -> None:
    monkeypatch.setenv("CCC_HOME", str(tmp_path / "h"))
    osa = _OsaRecorder((0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert terminal.start_job_launch("j1", timeout=6) == terminal.LAUNCHER_GHOSTTY
    _script, timeout, args = osa.calls[0]
    assert timeout == 6 and args[0] == "ccc start-job j1"
    assert f"CCC_HOME={tmp_path / 'h'}" in args[2:]
    assert any(item.startswith("PATH=") for item in args[2:])
    assert ghostty_cfg == []


def test_start_job_launch_tab_only_never_lands_in_tmux(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    # Ghostty refused: tab_only → "", tmux untouched.
    monkeypatch.setattr(terminal, "_osascript_detailed", _OsaRecorder((1, "", _DENIED)))
    assert terminal.start_job_launch("j1", tab_only=True) == ""
    assert ghostty_cfg == []
    # No osascript: nothing is tried, the "" carries the reason.
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": "/usr/bin/tmux"}))
    monkeypatch.setattr(
        terminal, "_osascript_detailed", lambda *_a, **_k: pytest.fail("nothing to try")
    )
    launcher = terminal.start_job_launch("j1", tab_only=True)
    assert launcher == "" and terminal.launch_reason(launcher) == terminal.REASON_NO_OSASCRIPT
    # launcher = "tmux": a tab-only caller gets "" and the reason, never a window.
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    launcher = terminal.start_job_launch("j1", tab_only=True)
    assert launcher == "" and terminal.launch_reason(launcher) == terminal.REASON_TMUX_MODE
    assert ghostty_cfg == []
    # Without tab_only the same host keeps its tmux route.
    assert terminal.start_job_launch("j1") == terminal.LAUNCHER_TMUX
    assert ghostty_cfg == ["ccc start-job j1"]


def test_start_job_launch_pinned_backend_overrides_the_config(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
    del no_applescript
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    osa = _OsaRecorder((0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert terminal.start_job_launch("j1", backend="ghostty", tab_only=True) == "ghostty"
    assert osa.calls[0][0] == terminal._APPLESCRIPT_GHOSTTY_TAB


def test_legacy_iterm_only_is_unchanged_under_ghostty(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    """``iterm_only=True`` = backend iterm + tab_only: the iTerm rungs, never Ghostty or tmux."""
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(
        terminal, "_osascript_detailed", lambda *_a, **_k: pytest.fail("Ghostty must not run")
    )
    typed: list[tuple[str, Any]] = []

    def fake_iterm(command: str, *timeout: Any) -> bool:
        typed.append((command, timeout))
        return True

    monkeypatch.setattr(terminal, "_iterm", fake_iterm)
    launcher = terminal.start_job_launch("j1", no_grant=True, timeout=5.0, iterm_only=True)
    assert launcher == terminal.LAUNCHER_ITERM_APPLESCRIPT
    assert typed == [("ccc start-job --no-grant j1", (5.0,))]
    # Both iTerm rungs refused: "" and no tmux window.
    monkeypatch.setattr(terminal, "_iterm", lambda _c, *_t: False)
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda _c: False)
    assert terminal.start_job_launch("j1", iterm_only=True) == ""
    assert ghostty_cfg == []


# ------------------------- Ghostty callers (tp#3396 B3) ------------------------- #
def _ghostty_surfaces(tmp_path: Any) -> dict[str, Any]:
    """Every generic-ladder caller, as a zero-argument launch (truthy = something landed)."""
    return {
        "start_job_launch": lambda: terminal.start_job_launch("j1"),
        "probe_launch": lambda: terminal.probe_launch()[1],
        "resume_in_new_tab": lambda: terminal.resume_in_new_tab(str(tmp_path), "s1"),
        "resume_halted_in_new_tab": lambda: terminal.resume_halted_in_new_tab(
            str(tmp_path), "s2", "/x/continue.py"
        ),
        "fire_attached_in_new_tab": lambda: terminal.fire_attached_in_new_tab("s3"),
        "fire_await_in_new_tab": lambda: terminal.fire_await_in_new_tab(7, "tok"),
        "launch_ccc_tab": terminal.launch_ccc_tab,
    }


@pytest.mark.parametrize(
    "surface",
    [
        "start_job_launch",
        "probe_launch",
        "resume_in_new_tab",
        "resume_halted_in_new_tab",
        "fire_attached_in_new_tab",
        "fire_await_in_new_tab",
        "launch_ccc_tab",
    ],
)
def test_every_generic_caller_lands_in_ghostty(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str], tmp_path: Any, surface: str
) -> None:
    """Under ``launcher = "ghostty"`` each caller runs the Ghostty tab script, never an
    iTerm rung (the fixture forbids them) and never tmux, and resolves the backend once."""
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    resolved: list[bool] = []
    real_resolve = terminal.resolve_backend

    def counting_resolve(*, allow_tmux: bool) -> terminal.Backend:
        resolved.append(allow_tmux)
        return real_resolve(allow_tmux=allow_tmux)

    monkeypatch.setattr(terminal, "resolve_backend", counting_resolve)
    osa = _OsaRecorder((0, _readback(), ""))
    monkeypatch.setattr(terminal, "_osascript_detailed", osa)
    assert _ghostty_surfaces(tmp_path)[surface]()
    assert [call[0] for call in osa.calls] == [terminal._APPLESCRIPT_GHOSTTY_TAB]
    assert ghostty_cfg == []
    assert len(resolved) == 1


def test_focus_tmux_window_uses_the_ghostty_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Attached client: Ghostty is activated (not iTerm2); none: a Ghostty tab attaches."""
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal, "_tmux_process_tree", lambda: ([], {}, {}))
    monkeypatch.setattr(terminal, "_tmux_pane_for_session", lambda *_a: ("ccc:3", "%7"))
    clients = {"out": "client-1\n"}

    def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        out = clients["out"] if argv[1] == "list-clients" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(terminal.subprocess, "run", fake_run)
    scripts: list[str] = []

    def fake_osascript(script: str, *_a: Any, **_k: Any) -> str:
        scripts.append(script)
        return ""

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    tabs: list[tuple[str, Any]] = []

    def fake_open_tab(command: str, **knobs: Any) -> str:
        tabs.append((command, knobs.get("backend")))
        return terminal.LAUNCHER_GHOSTTY

    monkeypatch.setattr(terminal, "_open_tab", fake_open_tab)
    assert terminal.focus_tmux_window("sid-1")
    assert scripts == [f'tell application id "{terminal.GHOSTTY_BUNDLE_ID}" to activate']
    assert not tabs
    clients["out"] = ""
    assert terminal.focus_tmux_window("sid-1")
    assert tabs == [("tmux attach -t ccc", "ghostty")]
    # Under the iTerm (and tmux) mode the old iTerm2 steps are unchanged.
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    clients["out"] = "client-1\n"
    assert terminal.focus_tmux_window("sid-1")
    assert scripts[-1] == 'tell application "iTerm2" to activate'


class _Row:
    def __init__(self, tty: str, command: str) -> None:
        self.ppid, self.tty, self.stat, self.command = 1, tty, "S", command


def test_focus_live_session_ladder(monkeypatch: pytest.MonkeyPatch) -> None:
    """iTerm tab → (ghostty mode) the Ghostty terminal on the live claude's tty → tmux."""
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    table = {41: _Row("ttys041", "claude --resume x"), 42: _Row("ttys042", "vim notes")}
    monkeypatch.setattr(terminal, "ps_table", lambda: table)
    focused: list[str] = []

    def fake_focus(tty: str) -> bool:
        focused.append(tty)
        return True

    monkeypatch.setattr(terminal, "focus_ghostty_tty", fake_focus)
    monkeypatch.setattr(terminal, "focus_iterm_session", lambda _i: False)
    monkeypatch.setattr(terminal, "focus_tmux_window", lambda _s: True)
    assert terminal.focus_live_session("s", "", 41) == "ghostty"
    assert focused == ["/dev/ttys041"]
    # A recycled pid (not claude any more) never focuses a stranger's terminal.
    assert terminal.focus_live_session("s", "", 42) == "tmux"
    assert terminal.focus_live_session("s", "", 0) == "tmux"
    assert focused == ["/dev/ttys041"]
    # The iTerm tab still wins first; under the iTerm mode Ghostty is never asked.
    monkeypatch.setattr(terminal, "focus_iterm_session", lambda _i: True)
    assert terminal.focus_live_session("s", "w0t0p0:U", 41) == "iterm"
    monkeypatch.setattr(terminal, "focus_iterm_session", lambda _i: False)
    monkeypatch.setattr(config, "load_config", lambda: _cfg("iterm"))
    assert terminal.focus_live_session("s", "w0t0p0:U", 41) == "tmux"
    monkeypatch.setattr(terminal, "focus_tmux_window", lambda _s: False)
    assert terminal.focus_live_session("s", "", 41) == ""
    assert focused == ["/dev/ttys041"]
    # Whichever terminal hosts the claude (its parents) is asked by tty, in any mode
    # (tp#3470): Ghostty under the iTerm mode, iTerm under the Ghostty mode.
    table[60] = _Row("??", "/Applications/Ghostty.app/Contents/MacOS/ghostty")
    table[70] = _Row("??", "/Applications/iTerm.app/Contents/MacOS/iTerm2")
    table[43] = _Row("ttys043", "claude")
    table[44] = _Row("ttys044", "claude --resume y")
    table[45] = _Row("ttys043", "python3 /x/.cache/claude-browser/helper.py")
    table[43].ppid, table[44].ppid, table[45].ppid = 60, 70, 43
    iterm_ttys: list[str] = []

    def fake_focus_tty(tty: str) -> bool:
        iterm_ttys.append(tty)
        return True

    monkeypatch.setattr(terminal, "focus_tty", fake_focus_tty)
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _GUI_APP_IN_ANCESTRY)
    assert terminal.session_terminal(43, table) == ("ghostty", "/dev/ttys043")
    assert terminal.session_terminal(42, table) == ("", "")
    assert terminal.focus_live_session("s", "", 43) == "ghostty"
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    assert terminal.focus_live_session("s", "", 44) == "iterm"
    assert (focused, iterm_ttys) == (["/dev/ttys041", "/dev/ttys043"], ["/dev/ttys044"])
    assert terminal.focus_session("/dev/ttys043", "") == ""
    # The tty's claude processes, outermost first (a helper naming claude sorts after).
    assert terminal.claude_pids_on_tty("/dev/ttys043", table) == [43, 45]
    assert terminal.terminal_app_of_bundle("com.mitchellh.ghostty") == "ghostty"
    assert terminal.terminal_app_of_bundle("com.apple.Safari") == ""
    # Terminal.app, a launcher's fallback surface (tp#3467 B7): named by bundle id and by
    # ancestry, focused and queried by tty through its own AppleScript (``tty of tab``).
    assert terminal.terminal_app_of_bundle("com.apple.Terminal") == "terminal"
    table[80] = _Row("??", "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal")
    table[46] = _Row("ttys046", "claude")
    table[46].ppid = 80
    assert terminal.session_terminal(46, table) == ("terminal", "/dev/ttys046")
    asked: list[tuple[str, tuple[str, ...]]] = []

    def fake_osascript(script: str, timeout: float = 10, args: Any = ()) -> str:
        del timeout
        asked.append((script, tuple(args)))
        return "true" if args else "/dev/ttys046"

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.focus_session("/dev/ttys046", "terminal") == "terminal"
    assert terminal.focused_tty("terminal") == "/dev/ttys046"
    assert [args for _script, args in asked] == [("/dev/ttys046",), ()]
    assert all('"com.apple.Terminal"' in script for script, _args in asked)


@pytest.mark.parametrize(
    ("out", "expected"), [("true\n", True), ("none\n", False), (None, None), ("odd", None)]
)
def test_focus_ghostty_match_tells_failure_from_no_match(
    monkeypatch: pytest.MonkeyPatch, out: str | None, expected: bool | None
) -> None:
    seen: list[tuple[str, ...]] = []

    def fake(script: str, timeout: float = 10, args: Any = ()) -> str | None:
        del timeout
        assert script == terminal._APPLESCRIPT_GHOSTTY_FIND
        seen.append(tuple(args))
        return out

    monkeypatch.setattr(terminal, "_osascript", fake)
    assert terminal.focus_ghostty_match("/dev/ttys001", 'ccc "TUI"') is expected
    assert seen == [("/dev/ttys001", 'ccc "TUI"')]  # argv items, never spliced


def test_iterm_only_helpers_are_inert_without_an_iterm_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Ghostty a session has no ``ITERM_SESSION_ID``: every iTerm-only helper returns
    its "nothing" value at once — no osascript, no iTerm2 API connection, no exception."""
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not reach iTerm2")

    for name in ("_osascript_detailed", "_iterm_api_auth_is_tcc_free"):
        monkeypatch.setattr(terminal, name, boom)
    monkeypatch.setattr(terminal.subprocess, "run", boom)
    assert terminal.send_text_via("", "hi") == ""
    assert terminal.send_text_detailed("", "hi")[0] == ""
    assert terminal.send_keys_via("", ["enter"]) == "none"
    assert terminal.type_into_iterm_session("", "hi") is False
    assert terminal.iterm_screen_tail("") is None
    assert terminal.iterm_session_vars("") is None
    assert terminal.read_session_pane("") is None
    assert terminal.iterm_session_tty("") == ""
    assert terminal.close_iterm_session("") == ""


# --- tp#3396 B4: tmux landing ids, refusal reasons, relay source probes ---------------


class _PrintingRun(_RunRecorder):
    """A ``_RunRecorder`` whose ``new-window`` prints *printed* (``-P -F``)."""

    def __init__(self, printed: str) -> None:
        super().__init__(has_session_rc=0)
        self.printed = printed

    def __call__(self, args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        done = super().__call__(args, **_kwargs)
        if args[1:2] == ["new-window"]:  # text=True: the real run returns str
            printed: Any = self.printed
            return subprocess.CompletedProcess(args, 0, stdout=printed)
        return done


def test_tmux_window_captures_the_window_and_pane_at_creation(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
    del no_applescript
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal.subprocess, "run", _PrintingRun("ccc:4 %17\n"))
    landing = terminal._tmux_window("x")
    assert landing == terminal.TmuxLanding("ccc", "ccc:4", "%17")
    assert landing.attach == "ccc:4"
    launcher = terminal.start_job_launch("sid-1")
    assert launcher == terminal.LAUNCHER_TMUX
    assert terminal.launch_tmux(launcher) == terminal.TmuxLanding("ccc", "ccc:4", "%17")


@pytest.mark.parametrize("printed", ["", "garbage", "ccc:4", "ccc:4 17"])
def test_tmux_window_without_ids_keeps_the_session(
    monkeypatch: pytest.MonkeyPatch, printed: str
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: _cfg("tmux"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal.subprocess, "run", _PrintingRun(printed))
    landing = terminal._tmux_window("x")
    assert landing == terminal.TmuxLanding("ccc") and landing  # opened: still truthy
    assert landing.attach == "ccc"


def test_tmux_fallback_of_the_tab_ladder_carries_its_landing(
    monkeypatch: pytest.MonkeyPatch, no_applescript: None
) -> None:
    del no_applescript
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(
        terminal, "_ghostty", lambda *_a, **_k: terminal.TabResult(terminal.TAB_REFUSED)
    )
    monkeypatch.setattr(
        terminal, "_tmux_window", lambda *_a, **_k: terminal.TmuxLanding("s", "s:2", "%3")
    )
    launcher = terminal._open_tab("x", tmux_fallback=True)
    assert launcher == terminal.LAUNCHER_TMUX
    assert terminal.launch_tmux(launcher) == terminal.TmuxLanding("s", "s:2", "%3")
    assert terminal.launch_tmux("tmux") is None  # a plain string carries none


def test_a_refused_ghostty_tab_names_its_reason(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    monkeypatch.setattr(terminal, "_osascript_detailed", _OsaRecorder((1, "", _DENIED)))
    launcher = terminal.start_job_launch("sid-1", tab_only=True, backend="ghostty")
    assert launcher == ""
    assert "Ghostty refused the tab" in terminal.launch_reason(launcher)
    assert "-1743" in terminal.launch_reason(launcher)
    assert ghostty_cfg == []  # tab-only: never tmux


def test_tab_only_without_osascript_is_a_reasoned_refusal(
    monkeypatch: pytest.MonkeyPatch, ghostty_cfg: list[str]
) -> None:
    monkeypatch.setattr(terminal.shutil, "which", _which({"osascript": None}))
    launcher = terminal.start_job_launch("sid-1", tab_only=True, backend="ghostty")
    assert launcher == "" and terminal.launch_reason(launcher) == terminal.REASON_NO_OSASCRIPT
    assert ghostty_cfg == []


# The real probes: tests/conftest.py stubs both for every test (tp#3396 B4).
_REAL_PANE_TTYS = terminal.tmux_pane_ttys
_REAL_GUI_APP = terminal.gui_app_in_ancestry


def _psrow(ppid: int, tty: str, command: str) -> Any:
    from command_center.snapshot import PsRow  # pylint: disable=import-outside-toplevel

    return PsRow(ppid, tty, "S", command)


@pytest.mark.parametrize(
    ("app_command", "expected"),
    [
        ("/Applications/Ghostty.app/Contents/MacOS/ghostty", "ghostty"),
        ("/Applications/iTerm.app/Contents/MacOS/iTerm2", "iterm"),
        ("/Users/u/Library/Application Support/iTerm2/iTermServer-3.6.0 x", "iterm"),
        ("tmux new-session -d -s ccc", ""),
        ("/usr/libexec/sshd-session", ""),
    ],
)
def test_gui_app_in_ancestry(app_command: str, expected: str) -> None:
    table = {
        42: _psrow(41, "ttys004", "claude --session-id x"),
        41: _psrow(40, "ttys004", "-zsh"),
        40: _psrow(1, "??", app_command),
    }
    assert _REAL_GUI_APP(42, table) == expected


@pytest.mark.parametrize(
    ("which", "result", "expected"),
    [
        (None, None, frozenset()),
        (
            "/usr/bin/tmux",
            (0, "/dev/ttys001\n/dev/ttys002\n", ""),
            {"/dev/ttys001", "/dev/ttys002"},
        ),
        ("/usr/bin/tmux", (1, "", "no server running on /tmp/tmux-501/default"), frozenset()),
        ("/usr/bin/tmux", (1, "", "error connecting to /tmp/tmux-501/default"), frozenset()),
        ("/usr/bin/tmux", (1, "", "something else"), None),
    ],
)
def test_tmux_pane_ttys(
    monkeypatch: pytest.MonkeyPatch,
    which: str | None,
    result: tuple[int, str, str] | None,
    expected: frozenset[str] | set[str] | None,
) -> None:
    monkeypatch.setattr(terminal.shutil, "which", _which({"tmux": which}))

    def run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args == ["/usr/bin/tmux", "list-panes", "-a", "-F", "#{pane_tty}"]
        assert result is not None
        return subprocess.CompletedProcess(args, result[0], stdout=result[1], stderr=result[2])

    monkeypatch.setattr(terminal.subprocess, "run", run)
    assert _REAL_PANE_TTYS() == expected
