"""Unit tests for the terminal/iTerm helpers (AppleScript stubbed out).

Also home to the Stop-chain DRAIN predicate (``drain_state`` / ``stop_hook_tokens`` /
``own_branch_pids`` and ``cli._wait_for_stop_drain``): no process is ever forked — every
test hands the predicate a hand-built ``ps`` table.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from command_center import terminal


def test_close_iterm_session_maps_osascript_output(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_osascript(script: str) -> str:
        captured["script"] = script
        return "tab\n"

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.close_iterm_session("w0t1p0:ABC-123") == "tab"
    # The UUID after the colon is what the AppleScript matches on.
    assert "ABC-123" in captured["script"]


def test_close_iterm_session_session_vs_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "_osascript", lambda _s: "session")
    assert terminal.close_iterm_session("w0t1p0:UUID") == "session"

    # Not located / unknown output -> "".
    monkeypatch.setattr(terminal, "_osascript", lambda _s: "")
    assert terminal.close_iterm_session("w0t1p0:UUID") == ""
    monkeypatch.setattr(terminal, "_osascript", lambda _s: "weird")
    assert terminal.close_iterm_session("w0t1p0:UUID") == ""


def test_close_iterm_session_no_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    # osascript missing / failed -> None -> "".
    monkeypatch.setattr(terminal, "_osascript", lambda _s: None)
    assert terminal.close_iterm_session("w0t1p0:UUID") == ""
    # No UUID at all -> "" without even invoking AppleScript.
    assert terminal.close_iterm_session(":") == ""
    assert terminal.close_iterm_session("") == ""


@pytest.mark.parametrize(
    ("answer", "closed"),
    [("true\n", True), ("moved", False), ("none", False), ("not-running", False), (None, False)],
)
def test_the_guarded_ghostty_close_matches_id_and_tty_in_one_call(
    monkeypatch: pytest.MonkeyPatch, answer: str | None, closed: bool
) -> None:
    """tp#3469 B3: one osascript gets the id AND the tty as argv items; it checks both
    before ``close`` (never ``close tab``) and never launches Ghostty."""
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_osascript(script: str, timeout: float = 10, args: tuple[str, ...] = ()) -> str | None:
        del timeout
        calls.append((script, tuple(args)))
        return answer

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.close_ghostty_terminal_guarded("G-1", "/dev/ttys009") is closed
    assert len(calls) == 1
    script, args = calls[0]
    assert args == ("G-1", "/dev/ttys009")
    assert "is not running then return" in script.split("tell application", 1)[0]
    guard = script.index("(tty of theTerm) is not wantTty")
    assert script.index("(id of theTerm) is wantId") < guard < script.index("close theTerm")
    assert "close tab" not in script and "G-1" not in script


@pytest.mark.parametrize(
    ("answer", "ids"),
    [
        ("ok\nG-1\nG-2\n", ("G-1", "G-2")),
        ("ok\n", ()),
        ("not-running\n", ()),
        ("garbage\n", None),
        (None, None),
    ],
)
def test_ghostty_terminal_ids_lists_the_full_collection_or_none(
    monkeypatch: pytest.MonkeyPatch, answer: str | None, ids: tuple[str, ...] | None
) -> None:
    """The close confirmation reads every terminal id (not one tty's): bounded, never
    launches Ghostty, ``None`` on a failed query (never read as "closed")."""
    calls: list[tuple[str, float]] = []

    def fake_osascript(script: str, timeout: float = 10, args: tuple[str, ...] = ()) -> str | None:
        assert not args
        calls.append((script, timeout))
        return answer

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.ghostty_terminal_ids() == ids
    script, timeout = calls[0]
    assert timeout == terminal.GHOSTTY_IDS_TIMEOUT_SEC
    assert script.index("is not running") < script.index("tell application")
    assert "tty of" not in script and "close" not in script


def test_the_guarded_ghostty_close_needs_both_needles(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_osascript(*_a: object, **_k: object) -> str:
        raise AssertionError("nothing to close: osascript must not run")

    monkeypatch.setattr(terminal, "_osascript", no_osascript)
    assert terminal.close_ghostty_terminal_guarded("", "/dev/ttys009") is False
    assert terminal.close_ghostty_terminal_guarded("G-1", "") is False


def test_gui_app_pid_names_the_app_process_in_the_ancestry() -> None:
    from command_center.snapshot import PsRow

    table = {
        1: PsRow(0, "", "S", "launchd"),
        900: PsRow(1, "", "S", "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
        4000: PsRow(900, "ttys009", "S", "-zsh"),
        4242: PsRow(4000, "ttys009", "S+", "claude"),
        7000: PsRow(1, "ttys011", "S", "-zsh"),
    }
    assert terminal.gui_app_pid(4242, table) == (terminal.BACKEND_GHOSTTY, 900)
    assert terminal.gui_app_pid(7000, table) == ("", 0)


@pytest.mark.parametrize(
    ("host", "want"),
    [
        (terminal.BACKEND_GHOSTTY, ("/dev/ttys009", "ghostty")),  # stale hint: Ghostty path
        (terminal.BACKEND_TERMINAL_APP, ("/dev/ttys009", "ghostty")),
        (terminal.BACKEND_ITERM, ("/dev/ttys001", "")),  # a live iTerm tab: unchanged
        ("", ("/dev/ttys001", "")),  # unknown host keeps the hint
    ],
)
def test_relaunch_tab_resolves_the_live_backend_before_the_iterm_hint(
    monkeypatch: pytest.MonkeyPatch, host: str, want: tuple[str, str]
) -> None:
    """A Ghostty tab opened from an iTerm shell inherits ``$ITERM_SESSION_ID``: the live
    host decides, so the relaunch goes to the hosting tab's tty, not the stale iTerm id."""
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: host)
    monkeypatch.setattr(terminal, "iterm_session_tty", lambda _sid: "/dev/ttys001")
    monkeypatch.setattr(
        terminal, "tty_input_target", lambda _pid, _t: ("ghostty", "/dev/ttys009", "")
    )
    _pane_pid, tty, backend, refusal = terminal.relaunch_tab("", "w0t1p0:STALE", 4242, {})
    assert ((tty, backend), refusal) == (want, "")


@pytest.mark.parametrize("outcome", ["delivered", "refused", "partial", "uncertain"])
@pytest.mark.parametrize(("text", "newline"), [("ccc codex-switch-exec t", True), ("", True)])
def test_term_type_line_returns_the_launchers_drive_result(
    monkeypatch: pytest.MonkeyPatch, outcome: str, text: str, newline: bool
) -> None:
    """The line (``input``) and the bare Return (``keys enter``) paths hand back the
    launcher's outcome unchanged; nothing to type is ``refused`` without a launcher run."""
    from command_center import termopen

    calls: list[str] = []

    def _input(_tty: str, _b: str, typed: str, **_kw: object) -> termopen.DriveResult:
        calls.append(f"input:{typed}")
        return termopen.DriveResult(outcome, "why")

    def _keys(_tty: str, _b: str, keys: list[str], **_kw: object) -> termopen.DriveResult:
        calls.append(f"keys:{','.join(keys)}")
        return termopen.DriveResult(outcome, "why")

    monkeypatch.setattr(termopen, "send_input", _input)
    monkeypatch.setattr(termopen, "send_keys", _keys)
    got = terminal.term_type_line("ghostty", "/dev/ttys009", text, newline=newline)
    assert got == termopen.DriveResult(outcome, "why")
    assert calls == [f"input:{text}" if text else "keys:enter"]
    empty = terminal.term_type_line("ghostty", "/dev/ttys009", "", newline=False)
    assert empty.outcome == termopen.REFUSED and len(calls) == 1


# --------------------------------------------------------------------------- #
# The Stop-chain drain predicate (tp#225)
#
# `close-now` / `switch-now` must decide when to KILL a Claude process. The predicate
# is deliberately tri-state: "cannot tell" is UNKNOWN, and the callers read that as
# "do not kill" — the file locks are protected by the store-side lease, never by this
# observation, so a detection weakness here can only cost a refused close.
# --------------------------------------------------------------------------- #
CLAUDE_PID = 4321


def _row(ppid: int, command: str):
    from command_center.snapshot import PsRow

    return PsRow(ppid, "ttys009", "S", command)


def _tree(**children: str) -> dict[int, object]:
    """A claude at ``CLAUDE_PID`` plus one child per ``pid<N>=<command>`` keyword."""
    table: dict[int, object] = {CLAUDE_PID: _row(1, "claude")}
    for name, command in children.items():
        table[int(name.removeprefix("pid"))] = _row(CLAUDE_PID, command)
    return table


def _write_project_settings(cwd: Path, command: str, name: str = "settings.json") -> None:
    import json

    claude = cwd / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (claude / name).write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8",
    )


def test_stop_hook_tokens_reads_the_account_and_project_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path-looking words and their basenames, from settings.json + the project's two files."""
    import json

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {"hooks": [{"type": "command", "command": "/opt/ccc hook stop"}]},
                        {"hooks": [{"type": "command", "command": "/etc/hooks/fmt.sh"}]},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    cwd = tmp_path / "repo"
    _write_project_settings(cwd, "/bin/zsh /Users/me/scripts/commit-all.sh --push")
    _write_project_settings(cwd, "node /Users/me/x/relay.mjs", name="settings.local.json")
    tokens = terminal.stop_hook_tokens(str(cwd))
    assert "commit-all.sh" in tokens and "/users/me/scripts/commit-all.sh" in tokens
    assert "relay.mjs" in tokens
    assert "fmt.sh" in tokens  # the account scope IS read — just not ccc's own entries
    assert "/opt/ccc" not in tokens  # ccc's own entry contributes nothing (multi-purpose bin)
    assert "--push" not in tokens and "node" not in tokens  # no slash / shell noise
    # An interpreter a hook is merely wrapped in is never a token: it would match every
    # unrelated zsh/python child of the observed claude.
    assert "/bin/zsh" not in tokens and "zsh" not in tokens


def test_stop_hook_tokens_tolerates_missing_and_invalid_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable or malformed scope contributes nothing and never raises."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "nowhere"))
    assert terminal.stop_hook_tokens("") == set()
    cwd = tmp_path / "repo"
    (cwd / ".claude").mkdir(parents=True)
    (cwd / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
    assert terminal.stop_hook_tokens(str(cwd)) == set()
    assert terminal.stop_hook_tokens("/no/such/directory") == set()


def test_stop_hook_tokens_never_carry_cccs_own_binary_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ccc's own Stop entries contribute NOTHING: `ccc` is a multi-purpose binary.

    Its path would match every `ccc statusline` / `ccc aim` / `ccc daemon` the status line
    spawns under the observed claude, so the chain would read RUNNING forever and no close
    would ever happen. ccc's own entries say `hook` anyway, which the over-match covers.
    """
    import json

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {"hooks": [{"type": "command", "command": "/opt/ccc hook stop"}]},
                        {"hooks": [{"type": "command", "command": "/opt/ccc hook release-locks"}]},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert terminal.stop_hook_tokens("") == set()
    # A foreign entry in the SAME list is still read.
    cwd = tmp_path / "repo"
    _write_project_settings(cwd, "/bin/zsh /Users/me/scripts/commit-all.sh")
    tokens = terminal.stop_hook_tokens(str(cwd))
    assert "commit-all.sh" in tokens
    assert not [token for token in tokens if token.endswith("/ccc") or token == "ccc"]


def test_drain_state_ignores_the_status_lines_own_ccc_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (tp#225 round B): `ccc statusline` under the bound claude is NOT a hook."""
    import json

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {"hooks": [{"type": "command", "command": "/opt/ccc hook stop"}]},
                        {"hooks": [{"type": "command", "command": "/opt/ccc hook release-locks"}]},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    tokens = terminal.stop_hook_tokens("")
    table = _tree(pid5001="/path/to/python3 /opt/ccc statusline --capture-usage")
    assert terminal.drain_state(CLAUDE_PID, table, tokens, set()) == (terminal.DRAIN_DRAINED, [])


def test_drain_state_finds_a_hook_command_that_never_says_hook(tmp_path: Path) -> None:
    """The whole point of the token scan: a foreign commit script is not called '*hook*'."""
    cwd = tmp_path / "repo"
    _write_project_settings(cwd, "/bin/zsh /Users/me/scripts/commit-all.sh")
    tokens = terminal.stop_hook_tokens(str(cwd))
    table = _tree(pid5001="/bin/zsh /Users/me/scripts/commit-all.sh")
    state, running = terminal.drain_state(CLAUDE_PID, table, tokens, set())
    assert state == terminal.DRAIN_RUNNING
    assert running == ["/bin/zsh /Users/me/scripts/commit-all.sh"]


def test_drain_state_keeps_a_long_lived_false_positive_running() -> None:
    """The `hook` substring over-match is deliberate: a false positive only costs a refusal."""
    table = _tree(pid5001="node /opt/webhook-relay/server.js")
    state, running = terminal.drain_state(CLAUDE_PID, table, set(), set())
    assert state == terminal.DRAIN_RUNNING and running


def test_drain_state_is_drained_when_only_unrelated_children_remain() -> None:
    """MCP servers and editors are not hooks — a quiet chain is DRAINED, not RUNNING."""
    table = _tree(pid5001="node /opt/mcp/server.js", pid5002="/usr/bin/vim")
    assert terminal.drain_state(CLAUDE_PID, table, set(), set()) == (terminal.DRAIN_DRAINED, [])


def test_drain_state_skips_a_keepwarm_timer_and_its_guard() -> None:
    """A keep-warm timer shell (and its keep-warm-guard child) never blocks a drain."""
    shell = (
        "/bin/zsh -c source snap.sh && eval '~/.claude/hooks/cc-keepwarm.sh 3000 /x/s.jsonl'"
        " < /dev/null && pwd -P >| /tmp/claude-bc68-cwd"
    )
    table = _tree(pid5001=shell)
    table[5002] = _row(5001, "Python /Users/me/.claude/hooks/keep-warm-guard.py -T 3000 /x/s.jsonl")
    assert terminal.drain_state(CLAUDE_PID, table, set(), set()) == (terminal.DRAIN_DRAINED, [])
    table[5003] = _row(CLAUDE_PID, "/bin/sh /Users/me/.claude/hooks/auto-commit.sh")
    state, running = terminal.drain_state(CLAUDE_PID, table, set(), set())
    assert state == terminal.DRAIN_RUNNING
    assert running == ["/bin/sh /Users/me/.claude/hooks/auto-commit.sh"]


_BASH_TOOL_SHELL = (
    "/bin/zsh -c source /Users/me/.claude/shell-snapshots/snapshot-zsh-1700000000-ab12.sh"
    " && setopt NO_EXTENDED_GLOB 2>/dev/null || true"
    " && eval 'tail -f /Users/me/.claude/hooks/x.log' < /dev/null && pwd -P >| /tmp/claude-1-cwd"
)


@pytest.mark.parametrize(
    ("sibling", "relay_state"),
    [
        (None, terminal.DRAIN_DRAINED),
        ("/bin/zsh /Users/me/.claude/run-stop-hook.sh", terminal.DRAIN_RUNNING),
        ("node /opt/plugins/codex/scripts/stop-review-gate-hook.mjs", terminal.DRAIN_RUNNING),
        ("python3 /x/hooks/scan.py shell-snapshots/snapshot-zsh-1.sh", terminal.DRAIN_RUNNING),
    ],
)
def test_drain_state_relay_skips_only_bash_tool_shells(
    sibling: str | None, relay_state: str
) -> None:
    """Regression: a long-lived Bash-tool shell mentioning `hooks/` blocked every relay close.

    A relay close skips it with its subtree; an ordinary close still counts it, and a real
    Stop hook or a non-Bash-tool process (wrong shape, plugin-scope hook) still blocks.
    """
    table = _tree(pid5001=_BASH_TOOL_SHELL)
    table[5002] = _row(5001, "tail -f /Users/me/.claude/hooks/x.log")
    if sibling is not None:
        table[5003] = _row(CLAUDE_PID, sibling)
    skipped: list[tuple[int, str]] = []
    state, running = terminal.drain_state(
        CLAUDE_PID, table, set(), set(), skip_bash_tool_shells=True, skipped=skipped
    )
    assert (state, running) == (relay_state, [sibling] if sibling else [])
    assert skipped == [(5001, _BASH_TOOL_SHELL)]
    assert terminal.drain_state(CLAUDE_PID, table, set(), set())[0] == terminal.DRAIN_RUNNING
    assert terminal.drain_state(CLAUDE_PID, {}, set(), set(), skip_bash_tool_shells=True) == (
        terminal.DRAIN_UNKNOWN,
        [],
    )


@pytest.mark.parametrize(
    "command",
    [
        "/opt/bin/notify.sh >/dev/null",
        "/opt/bin/notify.sh > /dev/null",
        "/opt/bin/notify.sh < /dev/null 2>&1",
        "/opt/bin/notify.sh 2>/dev/null",
        "/opt/bin/notify.sh &>/tmp/log",
    ],
)
def test_command_tokens_drop_redirects(command: str) -> None:
    """Regression: `cmd >/dev/null` made `null` a token matching any `< /dev/null` process."""
    tokens = terminal._command_tokens(command)
    assert tokens == {"/opt/bin/notify.sh", "notify.sh"}
    table = _tree(pid5001="cat < /dev/null")
    assert terminal.drain_state(CLAUDE_PID, table, tokens, set()) == (terminal.DRAIN_DRAINED, [])


# Claude Code's hardened git call as `ps` showed it live (sanitized): its stdin-watcher
# `/bin/sh -c …` wrapper (pid 20835, child of the claude at CLAUDE_PID) and the git child.
_GIT_FIXTURE = Path(__file__).parent / "fixtures" / "drain" / "git_fsmonitor.ps"
_WATCHER_PID, _GIT_PID = 20835, 20843
_REAL_HOOK = "/bin/zsh /Users/me/.claude/hooks/x.sh"
_PLUGIN_HOOK = "node /opt/plugins/codex/scripts/stop-review-gate-hook.mjs"
_CONFIGURED = "/bin/zsh /Users/me/scripts/commit-all.sh"


def _git_table(*, watcher: bool = True) -> dict[int, object]:
    """The fixture rows under a claude at CLAUDE_PID; without *watcher*, the git row alone."""
    from command_center import snapshot

    table: dict[int, object] = dict(snapshot.parse_ps(_GIT_FIXTURE.read_text(encoding="utf-8")))
    table[CLAUDE_PID] = _row(1, "claude")
    if not watcher:
        del table[_WATCHER_PID]
        table[_GIT_PID] = _row(CLAUDE_PID, table[_GIT_PID].command)  # type: ignore[attr-defined]
    return table


def test_the_git_fixture_is_the_live_shape() -> None:
    """The fixture keeps every word the over-match tripped on (28 hook pairs, `/dev/null`)."""
    table = _git_table()
    for pid in (_WATCHER_PID, _GIT_PID):
        command = table[pid].command  # type: ignore[attr-defined]
        assert command.count("-c hook.") == 28 and "-c core.hooksPath=/dev/null" in command
        assert "core.alternateRefsCommand=f() { git" in command
        assert command.endswith(" fsmonitor--daemon run")
    assert table[_WATCHER_PID].ppid == CLAUDE_PID  # type: ignore[attr-defined]
    assert table[_GIT_PID].ppid == _WATCHER_PID  # type: ignore[attr-defined]


@pytest.mark.parametrize("relay", [False, True])
@pytest.mark.parametrize("watcher", [True, False])
@pytest.mark.parametrize(
    ("extra", "under"),
    [
        (None, 0),
        (_REAL_HOOK, CLAUDE_PID),
        (_PLUGIN_HOOK, CLAUDE_PID),
        (_CONFIGURED, CLAUDE_PID),
        (_CONFIGURED, -1),  # beneath the git rows: no subtree pruning
    ],
)
def test_drain_state_ignores_claude_codes_hardened_git_call(
    relay: bool, watcher: bool, extra: str | None, under: int
) -> None:
    """Regression: a long-lived `git fsmonitor--daemon` read as a Stop hook named `null`.

    Its argv disables every git hook by name (`-c hook.<name>.enabled=false`), so the
    `hook` substring matched it and every close of its session was refused. Masked, the git
    rows drain; a real hook beside or beneath them still counts, with its original argv.
    """
    table = _git_table(watcher=watcher)
    if extra is not None:
        parent = under if under > 0 else (_WATCHER_PID if watcher else _GIT_PID)
        table[6001] = _row(parent, extra)
    tokens = terminal._command_tokens(_CONFIGURED)
    state, running = terminal.drain_state(
        CLAUDE_PID, table, tokens, set(), skip_bash_tool_shells=relay
    )
    if extra is None:
        assert (state, running) == (terminal.DRAIN_DRAINED, [])
    else:
        assert (state, running) == (terminal.DRAIN_RUNNING, [extra])
    assert terminal.drain_state(CLAUDE_PID, {}, tokens, set(), skip_bash_tool_shells=relay) == (
        terminal.DRAIN_UNKNOWN,
        [],
    )


@pytest.mark.parametrize("relay", [False, True])
@pytest.mark.parametrize(
    ("command", "state"),
    [
        ("python3 -m runner hook.stop.command=/repo/commit-all.sh", terminal.DRAIN_RUNNING),
        (
            "/opt/bin/runner -c hook.pre-commit.enabled=false -c core.hooksPath=/dev/null run",
            terminal.DRAIN_RUNNING,
        ),
        (
            "/usr/bin/git -c core.hooksPath=/dev/null log -- /Users/me/.claude/hooks/x.sh",
            terminal.DRAIN_RUNNING,
        ),
        ("/usr/bin/git -c core.hooksPath=/dev/null status", terminal.DRAIN_DRAINED),
        ("git --config-env=hook.x.command=X status", terminal.DRAIN_DRAINED),
        ("git --config-env HOOK.x.Command=X -C /repo status", terminal.DRAIN_DRAINED),
    ],
)
def test_drain_state_masks_hook_config_only_inside_a_git_call(
    relay: bool, command: str, state: str
) -> None:
    """Only a recognized git row loses its hook-config pairs; nothing else is masked."""
    table = _tree(pid5001=command)
    expected = (state, [command] if state == terminal.DRAIN_RUNNING else [])
    assert (
        terminal.drain_state(CLAUDE_PID, table, set(), set(), skip_bash_tool_shells=relay)
        == expected
    )


def test_git_hook_config_mask_keeps_everything_but_the_pairs() -> None:
    """Words after `--`, bare assignments and multi-word operands are never dropped."""
    from command_center import install

    mask = install.git_hook_config_mask
    words = "git -c hook.a.enabled=false -c alias.x=y -c hook.a.enabled status -c hook.b.c=d"
    assert mask(words.split()) == "git -c alias.x=y -c hook.a.enabled status -c hook.b.c=d".split()
    assert mask("git -- -c hook.a.b=c".split()) == "git -- -c hook.a.b=c".split()
    assert mask("sh /x/git -c hook.a.b=c".split()) == "sh /x/git -c hook.a.b=c".split()
    live = _git_table()[_GIT_PID].command.split()  # type: ignore[attr-defined]
    masked = " ".join(mask(live))
    assert "hook" not in masked.lower() and "/dev/null" not in masked
    assert "-c core.alternateRefsCommand=f() { git --git-dir=" in masked
    assert masked.endswith("-c core.safecrlf=false fsmonitor--daemon run")


def test_a_configured_git_call_yields_no_null_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a Stop command passing `core.hooksPath=/dev/null` made `null` a token."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "nowhere"))
    cwd = tmp_path / "repo"
    stop = "/bin/sh /repo/stop.sh /usr/bin/git -c core.hooksPath=/dev/null status"
    _write_project_settings(cwd, stop)
    tokens = terminal.stop_hook_tokens(str(cwd))
    assert "stop.sh" in tokens
    assert not [token for token in tokens if "null" in token]
    table = _tree(pid5001="cat /dev/null")
    assert terminal.drain_state(CLAUDE_PID, table, tokens, set()) == (terminal.DRAIN_DRAINED, [])


def test_drain_state_unknown_on_a_failed_observation() -> None:
    """`snapshot.read_ps` returns {} on ANY failure — an empty table is never proof of quiet."""
    assert terminal.drain_state(CLAUDE_PID, {}, set(), set()) == (terminal.DRAIN_UNKNOWN, [])
    assert terminal.drain_state(0, _tree(), set(), set()) == (terminal.DRAIN_UNKNOWN, [])
    # The pid is gone from the table, or the number now belongs to something else.
    assert terminal.drain_state(999, _tree(), set(), set()) == (terminal.DRAIN_UNKNOWN, [])
    table = _tree()
    table[CLAUDE_PID] = _row(1, "node /opt/some-other-agent.js")  # pid recycled
    assert terminal.drain_state(CLAUDE_PID, table, set(), set()) == (terminal.DRAIN_UNKNOWN, [])


def test_own_branch_exclusion_never_hides_a_sibling_hook() -> None:
    """The caller runs inside the tree it watches: skip ITS branch only, never a sibling."""
    import os

    me = os.getpid()
    table = _tree(pid5001="/bin/zsh /Users/me/.claude/run-stop-hook.sh")
    table[me] = _row(CLAUDE_PID, "ccc close-now --session s1")
    own = terminal.own_branch_pids(CLAUDE_PID, table)
    assert own == {me}
    state, running = terminal.drain_state(CLAUDE_PID, table, set(), own)
    assert state == terminal.DRAIN_RUNNING and running == [
        "/bin/zsh /Users/me/.claude/run-stop-hook.sh"
    ]
    # Without the sibling the caller's own branch alone is a drained chain.
    del table[5001]
    assert terminal.drain_state(CLAUDE_PID, table, set(), own) == (terminal.DRAIN_DRAINED, [])


def test_own_branch_pids_walks_only_up_to_the_bound_pid() -> None:
    """A chain deeper than one level is collected whole; anything above *pid* is not."""
    import os

    me = os.getpid()
    table = _tree()
    table[7000] = _row(CLAUDE_PID, "/bin/zsh -c ccc close-now")
    table[me] = _row(7000, "ccc close-now --session s1")
    table[9999] = _row(1, "launchd")  # not on the chain at all
    assert terminal.own_branch_pids(CLAUDE_PID, table) == {me, 7000}
    assert terminal.own_branch_pids(0, table) == set()


def test_wait_for_stop_drain_needs_two_consecutive_clean_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hook not yet spawned at the first scan must still prevent a DRAINED verdict."""
    from command_center import cli

    quiet = _tree(pid5001="node /opt/mcp/server.js")
    busy = _tree(pid5001="node /opt/mcp/server.js", pid5002="/bin/zsh /me/run-stop-hook.sh")
    scans = iter([quiet, busy, busy, busy, busy, busy, busy, busy])
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "ps_table", lambda: next(scans, busy))
    state, running = cli._wait_for_stop_drain(CLAUDE_PID, "", 0.05, 0.0)
    assert state == terminal.DRAIN_RUNNING and running


def test_wait_for_stop_drain_returns_drained_after_two_clean_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clean scans in a row (>= settle apart) are the proof close-now/switch-now need."""
    from command_center import cli

    quiet = _tree(pid5001="node /opt/mcp/server.js")
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "ps_table", lambda: quiet)
    assert cli._wait_for_stop_drain(CLAUDE_PID, "", 5.0, 0.0) == (terminal.DRAIN_DRAINED, [])


def test_wait_for_stop_drain_reports_unknown_when_ps_keeps_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An UNKNOWN scan resets the clean counter and is what the caller finally sees."""
    from command_center import cli

    quiet = _tree(pid5001="node /opt/mcp/server.js")
    scans = iter([quiet])  # one clean scan, then ps fails forever
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "ps_table", lambda: next(scans, {}))
    assert cli._wait_for_stop_drain(CLAUDE_PID, "", 0.05, 0.0) == (terminal.DRAIN_UNKNOWN, [])


# ---- probe_identity (tp#232) ----------------------------------------------
def test_probe_identity_types_every_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty table or start is PS_UNREADABLE, a missing pid PID_GONE — never an equal ""."""
    from command_center.snapshot import PsRow

    table = {7: PsRow(1, "ttys001", "S+", "claude"), 8: PsRow(1, "ttys001", "S", "node")}
    monkeypatch.setattr(terminal, "pid_start", lambda pid: "Tue" if pid in (7, 8) else "")
    assert terminal.probe_identity(0, table).kind == terminal.IDENTITY_PID_GONE
    assert terminal.probe_identity(7, {}).kind == terminal.IDENTITY_PS_UNREADABLE
    assert terminal.probe_identity(9, table).kind == terminal.IDENTITY_PID_GONE
    ok = terminal.probe_identity(7, table)
    assert (ok.kind, ok.start, ok.is_claude, ok.token(7)) == (
        terminal.IDENTITY_OK,
        "Tue",
        True,
        "7:Tue",
    )
    assert terminal.probe_identity(8, table).is_claude is False
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")
    unreadable = terminal.probe_identity(7, table)
    assert unreadable.kind == terminal.IDENTITY_PS_UNREADABLE and unreadable.token(7) == ""


# ---- a slow ps under load (tp#1868) ---------------------------------------
class _FakePs:
    """``subprocess.run`` for ``ps -p PID -o lstart=``: each answer a stamp, a return code
    or ``None`` (= a timeout); records the timeouts it was called with."""

    def __init__(self, *answers: str | int | None) -> None:
        self.answers = list(answers)
        self.timeouts: list[float] = []

    def __call__(self, argv: list[str], **kw: object) -> object:
        import subprocess

        assert argv[0] == "ps" and "lstart=" in argv, argv
        self.timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
        answer = self.answers.pop(0)
        if answer is None:
            raise subprocess.TimeoutExpired(argv, float(kw["timeout"]))  # type: ignore[arg-type]
        if isinstance(answer, int):
            return subprocess.CompletedProcess(argv, answer, "", "")
        return subprocess.CompletedProcess(argv, 0, answer + "\n", "")


@pytest.mark.parametrize(
    ("answers", "start", "timeouts"),
    [
        (("Sun Nov  8 04:00:00 2026",), "Sun Nov  8 04:00:00 2026", [5.0]),
        ((None, "Sun Nov  8 04:00:00 2026"), "Sun Nov  8 04:00:00 2026", [5.0, 15.0]),
        ((None, None), "", [5.0, 15.0]),
        ((1,), "", [5.0]),  # gone (or any non-timeout failure): never retried
    ],
)
def test_pid_start_retries_one_timeout_with_a_longer_budget(
    monkeypatch: pytest.MonkeyPatch,
    answers: tuple[str | int | None, ...],
    start: str,
    timeouts: list[float],
) -> None:
    fake = _FakePs(*answers)
    monkeypatch.setattr(terminal.subprocess, "run", fake)
    assert terminal.pid_start(4242) == start
    assert fake.timeouts == timeouts


def test_probe_identity_reads_an_empty_fresh_table_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center.snapshot import PsRow

    table = {7: PsRow(1, "ttys001", "S+", "claude")}
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "Tue")
    reads: list[dict[int, PsRow]] = [{}, table]
    monkeypatch.setattr(terminal, "ps_table", lambda: reads.pop(0))
    ok = terminal.probe_identity(7)
    assert (ok.kind, ok.token(7)) == (terminal.IDENTITY_OK, "7:Tue") and not reads
    reads[:] = [{}, {}]
    assert terminal.probe_identity(7).kind == terminal.IDENTITY_PS_UNREADABLE and not reads
    monkeypatch.setattr(terminal, "ps_table", lambda: pytest.fail("a given table is re-read"))
    assert terminal.probe_identity(7, {}).kind == terminal.IDENTITY_PS_UNREADABLE


def test_gone_never_reads_an_unreadable_start_as_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import handoff_close
    from command_center.snapshot import PsRow

    table = {7: PsRow(1, "ttys001", "S+", "claude")}
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")  # timed out twice
    assert handoff_close._gone(7, "Tue", table) is False
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "Wed")  # a recycled pid
    assert handoff_close._gone(7, "Tue", table) is True
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "Tue")
    assert handoff_close._gone(7, "Tue", table) is False
    assert handoff_close._gone(8, "Tue", table) is True
    assert handoff_close._gone(7, "Tue", {}) is False


# ---- tp#1868 B5: timeout vs failure, the close deadline, impatient probes --
@pytest.mark.parametrize(
    ("outcome", "timed_out"),
    [("timeout", True), ("oserror", False), ("exit1", False)],
)
def test_read_ps_tells_a_timeout_from_a_failure(
    monkeypatch: pytest.MonkeyPatch, outcome: str, timed_out: bool
) -> None:
    import subprocess

    from command_center import snapshot

    def _run(argv: list[str], **kw: object) -> object:
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, float(kw["timeout"]))  # type: ignore[arg-type]
        if outcome == "oserror":
            raise OSError("no ps")
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(snapshot.subprocess, "run", _run)
    table = snapshot.read_ps()
    assert table == {} and snapshot.ps_timed_out(table) is timed_out


def test_ps_reads_are_capped_by_the_close_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from command_center import snapshot

    now = [100.0]
    timeouts: list[float] = []

    def _run(argv: list[str], **kw: object) -> object:
        timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
        return subprocess.CompletedProcess(argv, 0, "Tue\n" if "lstart=" in argv else "", "")

    monkeypatch.setattr(terminal, "ps_clock", lambda: now[0])
    monkeypatch.setattr(subprocess, "run", _run)
    with terminal.ps_deadline(4.0):
        terminal.ps_table()
        assert terminal.pid_start(7) == "Tue"
        assert timeouts == [4.0, 4.0] and not terminal.ps_deadline_spent()
        now[0] = 104.0
        assert terminal.ps_deadline_spent()
        assert snapshot.ps_timed_out(terminal.ps_table()) and terminal.pid_start(7) == ""
        assert len(timeouts) == 2  # nothing ran once the budget was spent
    assert not terminal.ps_deadline_spent()  # the deadline ends with its block


def test_impatient_or_spent_probe_neither_rereads_nor_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center.snapshot import PsRow

    table = {7: PsRow(1, "ttys001", "S+", "claude")}
    reads: list[dict[int, PsRow]] = []
    monkeypatch.setattr(terminal, "ps_table", lambda: reads.pop(0))
    reads[:] = [{}, table]
    assert terminal.probe_identity(7, patient=False).kind == terminal.IDENTITY_PS_UNREADABLE
    assert reads == [table]  # no re-read
    fake = _FakePs(None, "Tue")
    monkeypatch.setattr(terminal.subprocess, "run", fake)
    assert terminal.probe_identity(7, table, patient=False).kind == terminal.IDENTITY_PS_UNREADABLE
    assert fake.timeouts == [5.0]  # no retry
    assert terminal.pid_start(7) == "Tue"  # outside the impatient probe: the retry is back
    now = [0.0]
    monkeypatch.setattr(terminal, "ps_clock", lambda: now[0])
    reads[:] = [{}, table]
    with terminal.ps_deadline(1.0):
        now[0] = 2.0
        assert terminal.probe_identity(7).kind == terminal.IDENTITY_PS_UNREADABLE
    assert reads == [table]
