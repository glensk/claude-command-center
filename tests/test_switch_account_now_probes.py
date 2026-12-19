"""Account switch: relaunch command, trust read-back and process probes."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
from switchnowstub import START, _ps_table
from switchstub import (
    ITERM,
    PID,
    SID,
)

from command_center import accounts, terminal
from command_center.adapters import claude as claude_adapter
from command_center.mem_token import TYPED_SNIPPET
from command_center.snapshot import PsRow


# --------------------------------------------------------------------------- #
# 5. accounts — the relaunch line and the trust read-back
# --------------------------------------------------------------------------- #
def test_relaunch_command_pins_a_non_default_account(
    two_accounts: tuple[Path, Path],
) -> None:
    """A named account exports ``CLAUDE_CONFIG_DIR`` inside a subshell, after a ``cd``."""
    _private, work = two_accounts
    assert accounts.relaunch_command(accounts.LaunchTarget(str(work)), SID, "/repo") == (
        f"cd /repo && ( unset CLAUDE_SECURESTORAGE_CONFIG_DIR; "
        f"export CLAUDE_CONFIG_DIR={shlex.quote(str(work))}; "
        "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
        f"{TYPED_SNIPPET}claude --resume {SID} )"
    )


def test_relaunch_command_unsets_both_vars_for_the_default_account(
    two_accounts: tuple[Path, Path],
) -> None:
    """The default seat is the UNSET-var account, so both vars are cleared in one unset."""
    private, _work = two_accounts
    assert accounts.relaunch_command(accounts.LaunchTarget(str(private)), SID, "/repo") == (
        f"cd /repo && ( unset CLAUDE_SECURESTORAGE_CONFIG_DIR CLAUDE_CONFIG_DIR; "
        "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
        f"{TYPED_SNIPPET}claude --resume {SID} )"
    )


def test_relaunch_command_adds_the_no_codex_kill_switch(
    two_accounts: tuple[Path, Path],
) -> None:
    """A no-codex row carries ``CCC_NO_CODEX=1`` into the relaunched session."""
    _private, work = two_accounts
    command = accounts.relaunch_command(
        accounts.LaunchTarget(str(work), no_codex=True), SID, "/repo"
    )
    assert "export CCC_NO_CODEX=1" in command


def test_relaunch_command_appends_a_shell_quoted_prompt(
    two_accounts: tuple[Path, Path],
) -> None:
    """The prompt is one quoted word after the id — `claude --resume <id> "<prompt>"`."""
    _private, work = two_accounts
    command = accounts.relaunch_command(
        accounts.LaunchTarget(str(work)), SID, "/repo", "keep going; now"
    )
    assert command.endswith(f"claude --resume {SID} -- 'keep going; now' )")


def test_relaunch_command_without_a_prompt_is_byte_identical_to_before(
    two_accounts: tuple[Path, Path],
) -> None:
    """The default stays the bare resume: no trailing space, no empty argument."""
    _private, work = two_accounts
    target = accounts.LaunchTarget(str(work))
    assert accounts.relaunch_command(target, SID, "/repo", "") == accounts.relaunch_command(
        target, SID, "/repo"
    )
    assert accounts.relaunch_command(target, SID, "/repo").endswith(f"claude --resume {SID} )")


def test_relaunch_command_omits_the_cd_without_a_cwd(two_accounts: tuple[Path, Path]) -> None:
    """An unknown cwd relaunches where the shell already is rather than guessing."""
    _private, work = two_accounts
    command = accounts.relaunch_command(accounts.LaunchTarget(str(work)), SID, "")
    assert not command.startswith("cd ") and "cd " not in command
    assert command.startswith("( unset ")


def test_is_trusted_reads_back_the_accepted_trust_flag(tmp_path: Path) -> None:
    """Only an explicit ``hasTrustDialogAccepted: true`` for the RESOLVED cwd counts."""
    work, repo = tmp_path / ".claude-work", tmp_path / "repo"
    work.mkdir()
    repo.mkdir()
    assert accounts.is_trusted(str(work), repo) is False  # no .claude.json at all
    path = work / ".claude.json"
    path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    assert accounts.is_trusted(str(work), repo) is False
    path.write_text(
        json.dumps({"projects": {str(repo.resolve()): {"hasTrustDialogAccepted": False}}}),
        encoding="utf-8",
    )
    assert accounts.is_trusted(str(work), repo) is False
    path.write_text(
        json.dumps({"projects": {str(repo.resolve()): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    assert accounts.is_trusted(str(work), repo) is True


# --------------------------------------------------------------------------- #
# 6. terminal — the process/tty primitives the relauncher trusts
# --------------------------------------------------------------------------- #


def test_pid_descends_from_walks_the_parent_chain() -> None:
    """Ancestry is transitive and reflexive, and a missing/reversed pair is never a match."""
    table = _ps_table()
    assert terminal.pid_descends_from(300, 100, table) is True
    assert terminal.pid_descends_from(400, 200, table) is True
    assert terminal.pid_descends_from(200, 200, table) is True
    assert terminal.pid_descends_from(100, 300, table) is False
    assert terminal.pid_descends_from(0, 100, table) is False


def test_pid_tty_normalizes_and_blanks_unknown_ttys() -> None:
    """``ps``'s bare name becomes ``/dev/<name>``; ``??`` and an absent pid are ``""``."""
    table = _ps_table()
    assert terminal.pid_tty(200, table) == "/dev/ttys003"
    assert terminal.pid_tty(400, table) == ""
    assert terminal.pid_tty(999, table) == ""


def test_pid_ancestry_returns_the_pid_and_every_parent() -> None:
    """The caller's own chain is what ``_background_work`` excludes from its veto."""
    assert terminal.pid_ancestry(300, _ps_table()) == frozenset({300, 200, 100, 1})


def test_pid_is_claude_matches_only_a_known_claude_command() -> None:
    """The bound pid must still be a claude — a shell or a gone pid never is."""
    table = _ps_table()
    assert terminal.pid_is_claude(200, table) is True
    assert terminal.pid_is_claude(100, table) is False
    assert terminal.pid_is_claude(0, table) is False


def test_live_hook_children_finds_hook_processes_but_not_mcp_servers() -> None:
    """The plain substring probe (no caller in ccc since tp#225; ``drain_state`` builds on it):
    a hook-looking descendant is found, an MCP server never counts."""
    found = terminal.live_hook_children(200, _ps_table())
    assert found == ["/bin/bash /Users/x/.claude/hooks/run-stop-hook.sh"]
    assert not terminal.live_hook_children(300, _ps_table())


@pytest.mark.parametrize(
    "rows, ready",
    [
        ({10: PsRow(1, "ttys003", "S+", "zsh")}, True),
        ({10: PsRow(1, "ttys003", "Ss+", "-zsh")}, True),
        ({10: PsRow(1, "ttys003", "S+", "/usr/local/bin/claude --resume s1")}, False),
        ({10: PsRow(1, "ttys003", "S+", "vim notes.md")}, False),
        ({10: PsRow(1, "ttys003", "Ss", "-zsh")}, False),
        ({}, False),
    ],
)
def test_tty_ready_for_input_requires_an_idle_posix_shell(
    rows: dict[int, Any], ready: bool
) -> None:
    """Ready = no claude on the tty and a POSIX shell holding the foreground group."""
    assert terminal.tty_ready_for_input("/dev/ttys003", rows) is ready


def test_type_into_iterm_session_escapes_the_text_into_the_applescript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The uuid selects the session and embedded quotes are escaped for the literal."""
    scripts: list[str] = []

    def fake_osascript(script: str, timeout: float = 10) -> str:
        del timeout
        scripts.append(script)
        return "ok"

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.type_into_iterm_session(ITERM, 'echo "hi"') is True
    assert "UUID" in scripts[0]
    assert 'echo \\"hi\\"' in scripts[0]
    assert terminal.type_into_iterm_session("", "text") is False


def test_type_into_iterm_session_falls_back_to_the_python_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When AppleScript delivers nothing the Python-API rung decides; both failing is False."""
    monkeypatch.setattr(terminal, "_osascript", lambda _script, timeout=10: None)
    monkeypatch.setattr(terminal, "send_text_to_session", lambda _sid, _text: False)
    assert terminal.type_into_iterm_session(ITERM, "text") is False


def test_iterm_session_tty_strips_the_osascript_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The AppleScript answer arrives with a trailing newline; the caller compares raw ttys."""
    monkeypatch.setattr(terminal, "_osascript", lambda _script, timeout=10: "/dev/ttys003\n")
    assert terminal.iterm_session_tty(ITERM) == "/dev/ttys003"
    assert terminal.iterm_session_tty("") == ""


def test_tmux_pane_info_parses_pid_and_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """``display-message`` returns a tab-separated pair; a missing tmux answers None."""
    monkeypatch.setattr(terminal.shutil, "which", lambda _name: "/usr/bin/tmux")
    monkeypatch.setattr(
        terminal.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="123\t/dev/ttys004\n", stderr=""
        ),
    )
    assert terminal.tmux_pane_info("%3") == (123, "/dev/ttys004")
    monkeypatch.setattr(terminal.shutil, "which", lambda _name: None)
    assert terminal.tmux_pane_info("%3") is None


def test_tmux_send_keys_sends_the_literal_text_then_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``-l`` keeps the relaunch line literal; a separate Enter submits it."""
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(terminal.shutil, "which", lambda _name: "/usr/bin/tmux")
    monkeypatch.setattr(terminal.subprocess, "run", fake_run)
    assert terminal.tmux_send_keys("%7", "claude --resume s1") is True
    assert calls == [
        ["/usr/bin/tmux", "send-keys", "-t", "%7", "-l", "claude --resume s1"],
        ["/usr/bin/tmux", "send-keys", "-t", "%7", "Enter"],
    ]


def test_pid_start_returns_the_stripped_ps_lstart(monkeypatch: pytest.MonkeyPatch) -> None:
    """The start time is compared verbatim across the hook wait, so it must be stable."""
    monkeypatch.setattr(
        terminal.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[], returncode=0, stdout=f"{START}\n", stderr=""
        ),
    )
    assert terminal.pid_start(PID) == START
    assert terminal.pid_start(0) == ""


# --------------------------------------------------------------------------- #
# 7. adapter — the `ignore` ancestry filter (a `!` command cannot veto itself)
# --------------------------------------------------------------------------- #
def test_has_background_task_skips_the_callers_own_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Bash-tool shell running ``! ccc switch-account`` must not veto its own switch."""
    monkeypatch.setattr(
        claude_adapter,
        "_children_map",
        lambda: {PID: [(9001, "bash --init-file /x/shell-snapshots/snapshot-abc")]},
    )
    adapter = claude_adapter.ClaudeAdapter()
    assert adapter.has_background_task(PID) is True
    assert adapter.has_background_task(PID, frozenset({9001})) is False


def test_has_subagent_skips_ignored_descendants(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ignored subtree is invisible to the subagent probe as well."""
    monkeypatch.setattr(
        claude_adapter, "_children_map", lambda: {PID: [(9002, "claude -p do the thing")]}
    )
    adapter = claude_adapter.ClaudeAdapter()
    assert adapter.has_subagent(PID) is True
    assert adapter.has_subagent(PID, frozenset({9002})) is False
