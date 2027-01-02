"""Account switch: ``switch-now`` types the relaunch into the tab."""

from __future__ import annotations

import shlex
import signal
from pathlib import Path
from typing import Any

import pytest
from landingstub import (
    NEW_PID,
    Probes,
    composer_screen,
    picker_screen,
    unknown_composer_screen,
)
from switchnowstub import (
    _DRAIN_TREE,
    _HOOK_SIBLING,
    _REAL_DRAIN_STATE,
    _SHELL_PID,
    _SIBLING_PID,
    START,
    TTY,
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

from command_center import accounts, cli, config, inflight, landing, terminal
from command_center.adapters import claude as claude_adapter
from command_center.mem_token import TYPED_SNIPPET
from command_center.models import LiveSession
from command_center.snapshot import PsRow
from command_center.store import Store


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


def _real_background_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``_prepare_now``'s stub of the check; the session has no child process."""
    monkeypatch.setattr(cli, "_background_work", inflight.background_work)
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {})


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


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("appears", ["counted", "uncounted", "unreadable"])
def test_switch_now_asks_for_background_work_again_right_before_the_signal(  # pylint: disable=too-many-positional-arguments
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    appears: str,
    force: bool,
) -> None:
    """Regression: only an automatic switch looked again after the hook wait, so an agent
    started meanwhile died with a typed one. *uncounted*: the first look has nothing to see
    (counter 0, no child, launch record not written yet)."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    _real_background_check(monkeypatch)
    env.args.force = force
    transcript = _transcript(two_accounts[0], env.args.cwd)

    def wait(*_args: object, **_kwargs: object) -> tuple[str, list[str]]:
        if appears == "counted":
            with Store() as store:
                store.ensure(SID, cwd=env.args.cwd)
                store.bump_subagents(SID, 1)
        elif appears == "uncounted":
            launch = {"toolUseResult": {"status": "async_launched", "agentId": "a1"}}
            _jsonl(transcript, [{"type": "user"}, launch])
        else:
            transcript.write_text("not json\n{}\n", encoding="utf-8")
        return terminal.DRAIN_DRAINED, []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", wait)
    assert cli.cmd_switch_now(env.args) == (0 if force else 1)
    assert env.kill.signals == ([(PID, signal.SIGTERM)] if force else [])
    if not force:
        assert "background work" in env.notes[0] and "Resume by hand" in env.notes[0]


def test_switch_now_keeps_a_start_counted_between_judging_and_reset(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: clearing a stale counter wiped an agent counted after the judgement."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    _real_background_check(monkeypatch)
    with Store() as store:
        store.ensure(SID, cwd=env.args.cwd)
        store.update_fields(SID, active_subagents=1, subagent_started_at=1)
    judge = cli._counter_split

    def judge_then_start(*args: Any) -> tuple[int, int]:
        verdict = judge(*args)
        with Store() as other:
            other.bump_subagents(SID, 1)
        return verdict

    monkeypatch.setattr(cli, "_counter_split", judge_then_start)
    assert cli.cmd_switch_now(env.args) == 1
    assert not env.kill.signals
    with Store() as store:
        assert store.active_subagents(SID) == 2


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


# --------------------------------------------------------------------------- #
# 5. the landing check after a delivered relaunch (read-only, no keystroke)
# --------------------------------------------------------------------------- #
_REAL_OBSERVE = landing.observe


class _KeySpy:
    """Every way ccc could press a key into a tab, recorded (the relaunch line aside)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lines: list[tuple[str, str, str]] = []
        self.keys: list[object] = []
        monkeypatch.setattr(terminal, "term_type_line", self._type_line)
        monkeypatch.setattr(terminal, "term_send_keys", lambda *a, **_k: self.keys.append(a))
        monkeypatch.setattr(terminal, "send_keys_via", lambda *a, **_k: self.keys.append(a))

    def _type_line(self, backend: str, tty: str, text: str, **_kw: object) -> object:
        from command_center import termopen

        self.lines.append((backend, tty, text))
        return termopen.DriveResult(termopen.DELIVERED)


def _ghostty_landing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pair: tuple[Path, Path],
    probes_for: Any,
) -> tuple[Any, Probes, _KeySpy]:
    """A Ghostty switch-now whose landing check runs for real against fake probes."""
    env = _prepare_now(tmp_path, monkeypatch, pair)
    env.args.iterm = ""
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: terminal.BACKEND_GHOSTTY)
    monkeypatch.setattr(terminal, "tty_input_target", lambda _p, _t: ("ghostty", TTY, ""))
    keys = _KeySpy(monkeypatch)
    probes = probes_for(env)
    monkeypatch.setattr(landing, "observe", _REAL_OBSERVE)
    monkeypatch.setattr(cli, "_landing_deps", probes.deps)
    return env, probes, keys


def _fresh(env: Any, work: Path) -> LiveSession:
    return LiveSession(NEW_PID, SID, env.args.cwd, alive=True, config_dir=str(work))


def _events() -> str:
    return (config.app_home() / "events.log").read_text(encoding="utf-8")


def test_switch_now_landing_confirms_the_composer_of_a_fresh_incarnation(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh target-seat process on the tab's tty plus a prompt-mode composer → ``landed``."""
    _private, work = two_accounts
    env, probes, keys = _ghostty_landing(
        tmp_path,
        monkeypatch,
        two_accounts,
        lambda e: Probes(tty=TTY, screens=[composer_screen()], entries=[_fresh(e, work)]),
    )
    assert cli.cmd_switch_now(env.args) == 0
    assert f"{SID}\tswitch-now\tlanded under 'work' via ghostty" in _events()
    with Store() as store:
        assert store.seat_fence(SID) is None  # the landing settled the move
    assert not env.notes
    assert len(keys.lines) == 1 and not keys.keys and not env.typed["iterm"]
    assert {r[:2] for r in probes.reads} == {("T-9", TTY)}
    assert all(0 < t <= 10 for t in probes.timeouts)


def test_switch_now_landing_on_the_picker_logs_and_notifies_the_recovery(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picker in the fixture's layout → exit 1, logged, the tab and recovery notified."""
    _private, work = two_accounts
    env, _probes, keys = _ghostty_landing(
        tmp_path,
        monkeypatch,
        two_accounts,
        lambda e: Probes(tty=TTY, screens=[picker_screen()], entries=[_fresh(e, work)]),
    )
    assert cli.cmd_switch_now(env.args) == 1
    log = _events()
    assert f"{SID}\tswitch-now\tparked on the account picker" in log
    assert f"{SID}\tswitch-now\tseat fenced: the row stays on 'private'" in log
    with Store() as store:
        fence = store.seat_fence(SID)
    assert fence is not None and fence.state == "picker_parked" and fence.failed_pid == NEW_PID
    assert "\tlanded" not in log
    assert len(env.notes) == 1
    note = env.notes[0]
    assert TTY in note and '"Exit Claude Code"' in note
    assert f"ccc resume-job {SID} -A private" in note
    assert len(keys.lines) == 1 and not keys.keys


@pytest.mark.parametrize(
    "case",
    ["unreadable", "old_composer_killed_pid", "old_composer_started_before", "unknown_mode"],
)
def test_switch_now_landing_unconfirmed_without_both_proofs(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """No fresh incarnation (the killed pid, a start before the dispatch) under an OLD
    composer, an ``unknown`` composer mode or an unreadable screen → ``landing unconfirmed``
    at the 30 s deadline, never ``landed``; the tab and recovery are notified."""
    import time as _time

    _private, work = two_accounts

    def probes_for(e: Any) -> Probes:
        fresh = _fresh(e, work)
        if case == "unreadable":
            return Probes(tty=TTY, screens=[None], entries=[fresh])
        if case == "unknown_mode":
            return Probes(tty=TTY, screens=[unknown_composer_screen()], entries=[fresh])
        if case == "old_composer_killed_pid":
            killed = LiveSession(PID, SID, e.args.cwd, alive=True, config_dir=str(work))
            return Probes(tty=TTY, screens=[composer_screen()], entries=[killed])
        return Probes(
            tty=TTY,
            screens=[composer_screen()],
            entries=[fresh],
            started=_time.time() - 3600,
        )

    env, probes, keys = _ghostty_landing(tmp_path, monkeypatch, two_accounts, probes_for)
    assert cli.cmd_switch_now(env.args) == 1
    log = _events()
    assert f"{SID}\tswitch-now\tlanding unconfirmed (" in log and "\tlanded" not in log
    assert len(env.notes) == 1
    note = env.notes[0]
    assert "landing unconfirmed" in note and f"ccc resume-job {SID} -A private" in note
    assert probes.clock.now >= 1000.0 + landing.DEADLINE_SEC
    assert len(keys.lines) == 1 and not keys.keys


def test_switch_now_landing_in_an_iterm_tab_is_unconfirmed_without_a_read(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """iTerm has no screen reader: ``landing unconfirmed`` at once, nothing read or pressed."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    probes = Probes(tty=TTY, screens=[composer_screen()])
    keys = _KeySpy(monkeypatch)
    monkeypatch.setattr(landing, "observe", _REAL_OBSERVE)
    monkeypatch.setattr(cli, "_landing_deps", probes.deps)
    assert cli.cmd_switch_now(env.args) == 1
    assert "landing unconfirmed (no screen reader for a iterm tab)" in _events()
    assert not probes.reads and not keys.lines and not keys.keys
    assert len(env.typed["iterm"]) == 1


def test_switch_now_landing_binds_the_known_tty_and_the_killed_pid(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The observer gets the tab's own tty, the target dir and the SIGTERM'd pid."""
    _private, work = two_accounts
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.iterm = ""
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: terminal.BACKEND_GHOSTTY)
    monkeypatch.setattr(terminal, "tty_input_target", lambda _p, _t: ("ghostty", TTY, ""))
    _KeySpy(monkeypatch)
    assert cli.cmd_switch_now(env.args) == 0
    assert len(env.observed) == 1
    surface, target = env.observed[0]
    assert (surface.backend, surface.tty, surface.bind_by_tty) == ("ghostty", TTY, True)
    assert (target.session_id, target.target, target.killed_pid) == (SID, str(work), PID)


# --------------------------------------------------------------------------- #
# 6. the shared Ghostty screen capture: one lock, one worker that always restores
# --------------------------------------------------------------------------- #
def _lock_free() -> bool:
    import fcntl
    import os

    path = terminal.screen_capture_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def _capture_workers() -> list[Any]:
    import threading

    return [t for t in threading.enumerate() if t.name == terminal.SCREEN_CAPTURE_THREAD]


def test_capture_watchdog_timeout_still_restores_the_clipboard_and_unlocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capture that outlives its caller's wait after replacing the clipboard: the caller
    gets ``None`` at its deadline, the worker still restores, then releases the lock."""
    import tempfile
    import threading

    dump_dir = Path(tempfile.mkdtemp())
    dump = dump_dir / "screen.txt"
    clipboard = {"value": "the user's clipboard"}
    replaced, proceed = threading.Event(), threading.Event()

    def fake_osascript(script: str, timeout: float = 10, args: Any = ()) -> str | None:
        assert script == terminal._APPLESCRIPT_GHOSTTY_SCREEN_FILE  # pylint: disable=protected-access
        assert args == ("T-1",) and timeout == terminal.SCREEN_CAPTURE_TIMEOUT_SEC
        saved = clipboard["value"]
        dump.write_text("screen\r\n", encoding="utf-8")
        clipboard["value"] = str(dump)
        replaced.set()
        proceed.wait(5)
        clipboard["value"] = saved
        return f"path:restored:{dump}"

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    assert terminal.ghostty_screen_dump("T-1", timeout=0.2) is None
    assert replaced.is_set() and clipboard["value"] == str(dump)
    assert not _lock_free()  # the worker still owns the capture
    [worker] = _capture_workers()
    assert not worker.daemon
    proceed.set()
    worker.join(5)
    assert not worker.is_alive()
    assert clipboard["value"] == "the user's clipboard"
    assert _lock_free()
    assert not dump.exists() and not dump_dir.exists()  # the dump (a possible draft) is gone


def test_bridge_draft_read_waits_on_the_capture_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge's draft read takes the same lock: it captures only once it is free."""
    import fcntl
    import os
    import threading

    from command_center import bridge_target

    calls: list[str] = []

    def fake_osascript(script: str, timeout: float = 10, args: Any = ()) -> str | None:
        del timeout
        calls.append(args[0])
        return "nopath" if script == terminal._APPLESCRIPT_GHOSTTY_SCREEN_FILE else None  # pylint: disable=protected-access

    monkeypatch.setattr(terminal, "_osascript", fake_osascript)
    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", lambda _tty, *_a: ("T-1",))
    monkeypatch.setattr(terminal, "tty_size", lambda _tty: (24, 80))
    path = terminal.screen_capture_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    result: list[object] = []
    reader = threading.Thread(
        target=lambda: result.append(bridge_target._default_draft_screen(TTY))  # pylint: disable=protected-access
    )
    try:
        reader.start()
        reader.join(0.3)
        assert reader.is_alive() and not calls  # waiting on the lock, nothing captured
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    reader.join(5)
    assert not reader.is_alive() and calls == ["T-1"] and result == [None]
    assert _lock_free()
