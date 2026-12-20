"""Terminal launcher: backend resolution, the surface env (tp#3396 B2) and tmux panes."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from launcherstub import _BOTH_TOOLS, _DENIED, _cfg, _OsaRecorder, _readback, _RunRecorder, _which

from command_center import config, terminal

# The real ancestry walk, captured before the autouse conftest fixture blanks it.
_GUI_APP_IN_ANCESTRY = terminal.gui_app_in_ancestry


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
    # Under term-open (tp#3467 B8d) the app its probe names is raised, never iTerm2, and
    # the attach tab opens through the launcher itself; a failed probe raises no app.
    monkeypatch.setattr(config, "load_config", lambda: _cfg("term-open"))
    probed = {"backend": "ghostty"}
    monkeypatch.setattr(terminal, "term_open_backend", lambda: probed["backend"])
    del scripts[:]
    assert terminal.focus_tmux_window("sid-1")
    clients["out"] = ""
    assert terminal.focus_tmux_window("sid-1")
    assert scripts == [f'tell application id "{terminal.GHOSTTY_BUNDLE_ID}" to activate']
    assert tabs[-1] == ("tmux attach -t ccc", "term-open")
    probed["backend"] = ""
    clients["out"] = "client-1\n"
    assert terminal.focus_tmux_window("sid-1")
    assert len(scripts) == 1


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


def test_focus_terminal_app_by_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Terminal.app, a launcher's fallback surface (tp#3467 B7): named by bundle id and by
    ancestry, focused and queried by tty through its own AppleScript (``tty of tab``)."""
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    monkeypatch.setattr(terminal.shutil, "which", _which(_BOTH_TOOLS))
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _GUI_APP_IN_ANCESTRY)
    table: dict[int, _Row] = {}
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
    from command_center.snapshot import PsRow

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
