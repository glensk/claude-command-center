"""Account switch: ``switch-now`` types the relaunch into the tab."""

from __future__ import annotations

import shlex
import signal
from pathlib import Path
from typing import Any

import pytest
from switchnowstub import (
    _DRAIN_TREE,
    _HOOK_SIBLING,
    _REAL_DRAIN_STATE,
    _SHELL_PID,
    _SIBLING_PID,
    START,
    _KillSpy,
    _prepare_now,
)
from switchstub import (
    ITERM,
    PID,
    SID,
    _jsonl,
    _transcript,
)

from command_center import accounts, cli, config, terminal
from command_center.mem_token import TYPED_SNIPPET
from command_center.models import LiveSession
from command_center.snapshot import PsRow


# --------------------------------------------------------------------------- #
# 4. cli — `ccc switch-now` types only when everything still holds
# --------------------------------------------------------------------------- #
def test_switch_now_types_the_exact_relaunch_into_the_iterm_tab(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The happy path SIGTERMs the bound pid, types the pinned resume and logs it silently."""
    _private, work = two_accounts
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    assert cli.cmd_switch_now(env.args) == 0
    expected = (
        f"cd {shlex.quote(env.args.cwd)} && ( unset CLAUDE_SECURESTORAGE_CONFIG_DIR; "
        f"export CLAUDE_CONFIG_DIR={shlex.quote(str(work))}; "
        "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
        f"{TYPED_SNIPPET}claude --resume {SID} )"
    )
    assert env.kill.signals == [(PID, signal.SIGTERM)]
    assert env.typed == {"iterm": [(ITERM, expected)], "tmux": []}
    assert not env.notes
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert "relaunched under" in log and "'work'" in log
    assert f"{SID}\tsession-close\tpid={PID} path=switch-now caller=" in log  # tp#1785


def test_switch_now_types_the_resume_with_the_prompt_appended(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt is Claude Code's positional argument, shell-quoted as one word."""
    _private, work = two_accounts
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "pick up the re-route"
    assert cli.cmd_switch_now(env.args) == 0
    expected = (
        f"cd {shlex.quote(env.args.cwd)} && ( unset CLAUDE_SECURESTORAGE_CONFIG_DIR; "
        f"export CLAUDE_CONFIG_DIR={shlex.quote(str(work))}; "
        "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
        f"{TYPED_SNIPPET}claude --resume {SID} "
        "-- 'pick up the re-route' )"
    )
    assert env.typed["iterm"] == [(ITERM, expected)]


def test_switch_now_refuses_a_prompt_with_control_characters(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing is signalled or typed when the prompt could break the typed line."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "go\rrm -rf /"
    assert cli.cmd_switch_now(env.args) == 1
    assert "control characters" in capsys.readouterr().err
    assert not env.kill.signals and env.typed == {"iterm": [], "tmux": []}


def test_switch_now_carries_the_no_codex_flag_into_the_typed_command(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--no-codex`` reaches the shell as the kill switch every integration honours."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.no_codex = True
    assert cli.cmd_switch_now(env.args) == 0
    assert "export CCC_NO_CODEX=1" in env.typed["iterm"][0][1]


@pytest.mark.parametrize("missing", ["source_dir", "cwd", "config_dir", "session"])
def test_switch_now_requires_every_immutable_launch_fact(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    """Nothing is ever defaulted: a missing argv fact aborts before any signal."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    setattr(env.args, missing, "")
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert not env.notes  # a malformed invocation is a bug, not a user-facing failure


def test_switch_now_refuses_a_cwd_with_control_characters(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The cwd goes into a typed shell line, so control characters abort before the kill."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.cwd = f"{env.args.cwd}\x01"
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert "control characters" in capsys.readouterr().err


def test_switch_now_requires_terminal_evidence_and_notifies_when_absent(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an iTerm id or a pane there is no tab to own — notify and stop."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.iterm = ""
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert env.notes and "claude --resume" in env.notes[0]


def test_switch_now_refuses_when_the_tabs_tty_is_unknown(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tty is what binds a pid to this tab; without it nothing may be signalled."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(terminal, "iterm_session_tty", lambda _sid: "")
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals and env.notes


def test_switch_now_rejects_a_registry_pid_on_a_different_tty(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no usable ``--pid`` hint the registry pid is accepted only on THIS tab's tty."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(terminal, "pid_is_claude", lambda _pid, _table: False)
    monkeypatch.setattr(terminal, "pid_tty", lambda _pid, _table: "/dev/ttys777")
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals and env.notes


def test_switch_now_falls_back_to_the_single_registry_pid_on_this_tty(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hookless invocation may bind the one registry pid — but only on the tab's own tty."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.pid = 0
    assert cli.cmd_switch_now(env.args) == 0
    assert env.kill.signals == [(PID, signal.SIGTERM)]


def test_switch_now_refuses_when_another_live_process_owns_the_session(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second live incarnation (a manual resume, a D9 conflict) makes the kill ambiguous."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(
        cli,
        "_strict_live_entries",
        lambda _sid: [LiveSession(PID, SID, env.args.cwd, alive=True), LiveSession(9999, SID, "")],
    )
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert env.notes and "9999" in env.notes[0]


def test_switch_now_vetoes_background_work_unless_the_arm_was_forced(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Background work blocks the kill; a forced arm already made that call at arm time."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(cli, "_background_work", lambda *_args, **_kwargs: ["agent a1"])
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    env.args.force = True
    assert cli.cmd_switch_now(env.args) == 0
    assert env.kill.signals == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("drift", ["email", "trust", "transcript"])
def test_switch_now_revalidates_the_target_before_signalling(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    """Identity, trust and a shared transcript are re-checked — drift aborts before the kill."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    if drift == "email":
        monkeypatch.setattr(accounts, "account_email", lambda _directory: "stranger@example.com")
    elif drift == "trust":
        monkeypatch.setattr(accounts, "is_trusted", lambda *_args, **_kwargs: False)
    else:
        projects = Path(env.args.config_dir) / "projects"
        projects.unlink()  # replace the shared symlink with an independent copy
        _jsonl(_transcript(Path(env.args.config_dir), env.args.cwd))
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals and env.notes


def test_switch_now_waits_out_the_stop_hook_chain_before_the_kill(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hook children that never finish (auto-commit, linters) time out instead of being cut off."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(
        cli,
        "_wait_for_stop_drain",
        lambda *_a, **_k: (terminal.DRAIN_RUNNING, ["/bin/zsh /me/.claude/run-stop-hook.sh"]),
    )
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert env.notes and "Stop hooks still running" in env.notes[0]
    assert "run-stop-hook.sh" in env.notes[0]


def test_switch_now_refuses_when_the_stop_chain_cannot_be_observed(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """UNKNOWN (an unreadable ps, a pid that vanished) is fail-closed: nothing is signalled."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(cli, "_wait_for_stop_drain", lambda *_a, **_k: (terminal.DRAIN_UNKNOWN, []))
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert env.notes and "could not be observed" in env.notes[0]


@pytest.mark.parametrize(
    ("over", "table", "refusal"),
    [
        ({"force": True}, _DRAIN_TREE, ""),
        ({}, _DRAIN_TREE, "Stop hooks still running"),
        ({"force": True, "auto": True}, _DRAIN_TREE, "Stop hooks still running"),
        ({"force": True}, {**_DRAIN_TREE, _SIBLING_PID: _HOOK_SIBLING}, "Stop hooks still running"),
        ({"force": True}, {}, "could not be observed"),
    ],
    ids=["forced", "unforced", "auto-forced", "forced-hook-sibling", "forced-empty-ps"],
)
def test_switch_now_forced_drain_skips_bash_tool_shells(  # pylint: disable=too-many-positional-arguments
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
    over: dict[str, object],
    table: dict[int, PsRow],
    refusal: str,
) -> None:
    """A manually forced switch-now's Stop drain leaves Bash-tool shells and their subtrees
    out; unforced, `--auto` and a real Stop-hook sibling still refuse."""
    import time

    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    for key, value in over.items():
        setattr(env.args, key, value)
    # The REAL drain predicate (``_prepare_now`` stubs its verdict) over the synthetic tree.
    monkeypatch.setattr(terminal, "drain_state", _REAL_DRAIN_STATE)
    monkeypatch.setattr(terminal, "ps_table", lambda: dict(table))
    real_wait = cli._wait_for_stop_drain

    def fake_clock_wait(*args: Any, **kwargs: Any) -> tuple[str, list[str]]:
        """The real drain wait on a fake monotonic clock (0.25 s per reading)."""
        ticks = iter(range(10_000))
        with pytest.MonkeyPatch.context() as scoped:
            scoped.setattr(time, "monotonic", lambda: next(ticks) * 0.25)
            return real_wait(*args, **kwargs)

    monkeypatch.setattr(cli, "_wait_for_stop_drain", fake_clock_wait)
    rc = cli.cmd_switch_now(env.args)
    log_path = config.app_home() / "events.log"
    log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    debug = [line for line in log.splitlines() if "DEBUG drain skipped Bash-tool shells" in line]
    if not refusal:
        assert rc == 0
        assert env.kill.signals == [(PID, signal.SIGTERM)]
        assert len(debug) == 1 and debug[0].endswith(f"pids {_SHELL_PID}")
        assert "git commit" not in debug[0] and "snapshot" not in debug[0]
        return
    assert rc == 1
    assert not env.kill.signals
    assert env.typed == {"iterm": [], "tmux": []}
    assert env.notes and refusal in env.notes[0]


def test_switch_now_refuses_a_pid_recycled_during_the_hook_wait(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different start time means the number was handed to a newcomer — never signal it."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    starts = iter([START, "Wed Sep  3 07:00:00 2026"])
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, "later"))
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    assert env.notes and "recycled" in env.notes[0]


def test_switch_now_refuses_to_type_when_the_process_never_exits(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text typed while Claude still owns the tty lands in its composer, not the shell."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    survivor = _KillSpy(exits=False)
    monkeypatch.setattr(cli.os, "kill", survivor)
    assert cli.cmd_switch_now(env.args) == 1
    assert survivor.signals == [(PID, signal.SIGTERM)]
    assert env.typed == {"iterm": [], "tmux": []}
    assert env.notes and "still alive" in env.notes[0]


def test_switch_now_refuses_a_tty_that_never_returns_to_a_shell_prompt(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keystrokes are only safe once a POSIX shell owns the foreground process group."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(terminal, "tty_ready_for_input", lambda *_args: False)
    assert cli.cmd_switch_now(env.args) == 1
    assert env.kill.signals == [(PID, signal.SIGTERM)]
    assert env.typed == {"iterm": [], "tmux": []}
    assert env.notes and "POSIX shell prompt" in env.notes[0]


def test_switch_now_notifies_the_manual_command_when_typing_fails(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed delivery never opens a new tab — the user gets the command to run instead."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    monkeypatch.setattr(terminal, "type_into_iterm_session", lambda _sid, _text: False)
    assert cli.cmd_switch_now(env.args) == 1
    assert env.notes and "could not type" in env.notes[0]
    assert "claude --resume" in env.notes[0]
