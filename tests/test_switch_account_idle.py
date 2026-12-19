"""Account switch: background work, keep-warm timers and idle sessions (-k, --now refusals)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from adapterstub import _bg_bash_result, _bg_bash_use
from switchstub import (
    PID,
    SID,
    _jsonl,
    _live,
    _prepare_arm,
    _recorder,
    _tab_row,
    _transcript,
)

from command_center import accounts, cli
from command_center.adapters import claude as claude_adapter
from command_center.store import Store

_KEEPWARM_CMD = "~/.claude/hooks/cc-keepwarm.sh 3000 /home/user/.claude/projects/p/s.jsonl"


def _bg_bash(use_id: str, task_id: str, command: str) -> list[object]:
    """The two records of a ``run_in_background`` Bash launch: the tool_use, its result."""
    return [_bg_bash_use(use_id, command), _bg_bash_result(use_id, task_id)]


def test_background_work_ignores_keepwarm_timers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keep-warm timer never vetoes a switch — in the transcript or the process tree.

    It only sleeps and re-pings the prompt cache; the relaunched session re-arms its own.
    A normal background Bash task and a background agent still veto, as before.
    """
    snap = "/x/shell-snapshots/snapshot-zsh-1.sh"
    shell = f"/bin/zsh -c source {snap} 2>/dev/null || true && eval '{_KEEPWARM_CMD}'"
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {PID: [(9001, shell)]})
    adapter = claude_adapter.ClaudeAdapter()
    only = _jsonl(tmp_path / "only.jsonl", _bg_bash("tu-kw", "bu6hguu1u", _KEEPWARM_CMD))
    timers: list[str] = []
    assert not cli._background_work(adapter, PID, only, keepwarm=timers)
    assert timers == ["bu6hguu1u"]

    agent = {
        "type": "user",
        "toolUseResult": {"status": "async_launched", "agentId": "a-1"},
        "message": {"role": "user", "content": []},
    }
    mixed = _jsonl(
        tmp_path / "mixed.jsonl",
        [
            *_bg_bash("tu-kw", "bu6hguu1u", _KEEPWARM_CMD),
            *_bg_bash("tu-run", "b-run", "pytest -q"),
            agent,
        ],
    )
    reasons = cli._background_work(adapter, PID, mixed)
    assert reasons == ["background task(s) not yet reported back: b-run, a-1"]


def test_switch_account_reports_ignored_keepwarm_timers(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A switch that skipped keep-warm timers says so in one stderr line."""
    _prepare_arm(monkeypatch, two_accounts)

    def fake(*_args: object, keepwarm: list[str] | None = None, **_kwargs: object) -> list[str]:
        if keepwarm is not None:
            keepwarm.extend(["kw1", "kw2"])
        return []

    monkeypatch.setattr(cli, "_background_work", fake)
    assert cli.main(["switch-account", "work", "-s", SID]) == 0
    assert "ccc: ignoring 2 keep-warm timer(s) (disposable)" in capsys.readouterr().err


def test_switch_account_feeds_the_stored_subagent_count_into_the_veto(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The arm path reads the counter from the store and hands it to ``_background_work``."""
    _prepare_arm(monkeypatch, two_accounts)
    with Store() as store:
        store.ensure(SID, cwd=os.getcwd())
        store.bump_subagents(SID, 2)
    seen: dict[str, Any] = {}

    def spy(*_args: Any, **kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return []

    monkeypatch.setattr(cli, "_background_work", spy)
    assert cli.main(["switch-account", "work", "-s", SID]) == 0
    assert seen["active_subagents"] == 2


@pytest.mark.parametrize("drift", ["target-not-its-email", "both-dirs-one-identity"])
def test_switch_account_refuses_account_identity_drift(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    drift: str,
) -> None:
    """A hard-linked label logged in as someone else, or two dirs on one seat, cannot arm."""
    _prepare_arm(monkeypatch, two_accounts)
    if drift == "target-not-its-email":
        monkeypatch.setattr(accounts, "account_email", lambda _directory: "stranger@example.com")
    else:
        monkeypatch.setattr(accounts, "account_email", lambda _directory: "w@example.com")
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "logged in as" in capsys.readouterr().err


def test_switch_account_requires_confirmed_trust_for_the_target(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unconfirmed trust flag would park the relaunch on the trust dialog forever."""
    _prepare_arm(monkeypatch, two_accounts)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_args, **_kwargs: False)
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "trusted" in capsys.readouterr().err


def test_switch_account_refuses_a_cwd_with_control_characters(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The cwd is typed into a shell verbatim, so a control character is a hard refusal."""
    private, _work = two_accounts
    _prepare_arm(monkeypatch, two_accounts, live=_live("/re\x01po", private), inside=False)
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == 1
    assert "control characters" in capsys.readouterr().err


def test_switch_account_now_spawns_the_relauncher_without_arming_a_turn(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``-N`` needs no model turn: it spawns switch-now and leaves only the expectation."""
    private, work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private), inside=False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == 0
    assert len(calls) == 1
    argv = calls[0]
    assert argv[0] == "switch-now"
    assert argv[argv.index("--pid") + 1] == str(PID)
    assert argv[argv.index("--source-dir") + 1] == str(private)
    assert argv[argv.index("--cwd") + 1] == str(repo)
    assert argv[argv.index("--config-dir") + 1] == str(work)
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    assert (row.switch_config_dir, row.switch_requested_at) == (str(work), 0)


def test_switch_account_now_spawns_the_relauncher_with_the_continue_prompt(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The quota escape hatch (`/cwork-to-cpriv-cache-write-hit`) hands the prompt to switch-now."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private), inside=False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert cli.main(["switch-account", "work", "-s", SID, "-N", "-p"]) == 0
    argv = calls[0]
    assert argv[argv.index("--prompt") + 1] == cli.SWITCH_CONTINUE_PROMPT
    # -N arms nothing, so the prompt must not linger in the row either.
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.switch_prompt == ""


@pytest.mark.parametrize("halted", [False, True])
def test_switch_account_now_refuses_a_busy_session_unless_it_is_rate_limit_halted(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    halted: bool,
) -> None:
    """A live turn must not be cut off — but a rate-limit halt is exactly what ``-N`` is for."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(
        monkeypatch,
        two_accounts,
        live=_live(str(repo), private, status="busy"),
        inside=False,
    )
    monkeypatch.setattr(cli.ClaudeAdapter, "is_halted", lambda _self, _cwd, _sid: halted)
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder([]))
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == (0 if halted else 1)
    if not halted:
        assert "mid-turn" in capsys.readouterr().err


@pytest.mark.parametrize(("turn_active", "allowed"), [(False, True), (True, False), (None, False)])
def test_switch_account_now_shell_status_reads_the_turn(  # pylint: disable=too-many-positional-arguments
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    turn_active: bool | None,
    allowed: bool,
) -> None:
    """tp#1667: ``shell`` with no open turn is idle; an open or unknown turn stays busy."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(
        monkeypatch,
        two_accounts,
        live=_live(str(repo), private, status="shell"),
        inside=False,
    )
    monkeypatch.setattr(cli.ClaudeAdapter, "is_halted", lambda _self, _cwd, _sid: False)
    monkeypatch.setattr(
        "command_center.adapters.claude.transcript_turn_in_flight", lambda _path: turn_active
    )
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder([]))
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == (0 if allowed else 1)
    if not allowed:
        assert "mid-turn" in capsys.readouterr().err


# The state test behind `-K` (`/cwork-to-cpriv-cache-write-hit`): a switch must not turn an
# idle session into a running one (2026-09-09): a long-idle session moved to the other seat
# relaunched and started working, because the slash command hard-coded `-p`.
_HALT_TEXT = "You've hit your session limit \u00b7 resets 6:40pm"


_OVERLOAD_TEXT = "Server is temporarily limiting requests (not your usage limit) \u00b7 retrying"


def _halt_records(text: str) -> list[object]:
    """A transcript whose last main-chain assistant record is an API-error halt."""
    return [
        {"type": "user", "message": {"role": "user", "content": "go"}},
        {
            "type": "assistant",
            "uuid": "halt-1",
            "timestamp": "2026-09-09T13:30:48.440Z",
            "isApiErrorMessage": True,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        },
    ]


def _prompt_of(argv: list[str]) -> str:
    """The ``--prompt`` value ``switch-now`` was spawned with ("" when there is none)."""
    return argv[argv.index("--prompt") + 1] if "--prompt" in argv else ""


def _run_switch_k(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    records: list[object] | None = None,
    status: str = "idle",
    extra: tuple[str, ...] = (),
) -> tuple[int, list[list[str]]]:
    """Run ``switch-account work -N -K`` against a transcript and return (code, spawns)."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(
        monkeypatch, two_accounts, live=_live(str(repo), private, status=status), inside=False
    )
    if records is not None:
        _jsonl(_transcript(private, str(repo)), records)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    code = cli.main(["switch-account", "work", "-s", SID, "-N", "-K", *extra])
    return code, calls


def test_switch_account_k_keeps_an_idle_session_idle(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing interrupted this session, so the relaunch carries NO prompt — and says so."""
    code, calls = _run_switch_k(two_accounts, monkeypatch, tmp_path)
    assert code == 0
    assert _prompt_of(calls[0]) == ""
    assert "lands IDLE" in capsys.readouterr().out


def test_switch_account_k_continues_a_usage_limit_halt(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A turn that died on the account's usage limit is unfinished work: it resumes."""
    code, calls = _run_switch_k(
        two_accounts, monkeypatch, tmp_path, records=_halt_records(_HALT_TEXT)
    )
    assert code == 0
    assert _prompt_of(calls[0]) == cli.SWITCH_CONTINUE_PROMPT


def test_switch_account_k_ignores_a_server_side_overload_halt(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A transient 429 is not the user's allowance — the other seat hits the same server."""
    code, calls = _run_switch_k(
        two_accounts, monkeypatch, tmp_path, records=_halt_records(_OVERLOAD_TEXT)
    )
    assert code == 0
    assert _prompt_of(calls[0]) == ""


def test_switch_account_k_continues_a_turn_that_force_cut_off(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``-f`` on a live turn interrupts real work, so the relaunch picks it back up."""
    code, calls = _run_switch_k(two_accounts, monkeypatch, tmp_path, status="busy", extra=("-f",))
    assert code == 0
    assert _prompt_of(calls[0]) == cli.SWITCH_CONTINUE_PROMPT


@pytest.mark.parametrize(
    ("extra", "expected"),
    [(("-p", "do the thing"), "do the thing"), (("-C",), ""), (("-p",), "continue")],
)
def test_switch_account_explicit_prompt_flags_beat_the_k_gate(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra: tuple[str, ...],
    expected: str,
) -> None:
    """``-K`` only DECIDES an open question: -p/-C answered it, halt or not."""
    code, calls = _run_switch_k(
        two_accounts, monkeypatch, tmp_path, records=_halt_records(_HALT_TEXT), extra=extra
    )
    assert code == 0
    assert _prompt_of(calls[0]) == expected


def test_switch_account_without_k_never_probes_the_halt(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The automatic failover (limitswitch, explicit -p) must not pay for the state test."""
    monkeypatch.setattr(
        cli, "_usage_limit_halt", lambda *_a, **_k: pytest.fail("gate ran without -K")
    )
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private), inside=False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert cli.main(["switch-account", "work", "-s", SID, "-N", "-p"]) == 0
    assert _prompt_of(calls[0]) == cli.SWITCH_CONTINUE_PROMPT


def test_switch_account_now_refuses_without_any_terminal_evidence(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no iTerm tab id and no tmux pane there is nowhere to type the relaunch."""
    private, _work = two_accounts
    repo = tmp_path / "repo"
    repo.mkdir()
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private), inside=False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == 1
    assert "no terminal is recorded" in capsys.readouterr().err
    assert not calls
