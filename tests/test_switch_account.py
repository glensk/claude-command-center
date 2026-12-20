"""Tests for ``ccc switch-account`` / ``ccc switch-now`` — the fail-closed account relaunch.

Five layers, all hermetic (no real osascript / tmux / ps / kill / notification / network):

* :mod:`command_center.store` — the atomic one-shot after-turn claim and its expectation.
* :mod:`command_center.hooks` — what the ``release-locks`` Stop hook spawns, and the
  SessionStart consumption of the expectation.
* ``cli.cmd_switch_account`` — every guard that must refuse to arm.
* ``cli.cmd_switch_now`` — every guard that must refuse to signal or type.
* the primitives the two commands stand on (:mod:`command_center.accounts`,
  :mod:`command_center.terminal`, the adapter's ``ignore`` ancestry filter).

``pending_background_work`` itself is covered in ``tests/test_adapter.py``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from switchstub import (
    ITERM,
    PID,
    SID,
    _jsonl,
    _live,
    _prepare_arm,
    _recorder,
    _tab_row,
    _transcript,
)

from command_center import cli, hooks, terminal
from command_center.adapters import claude as claude_adapter
from command_center.models import CloseClaim, LiveSession, SwitchClaim, now_ms
from command_center.store import Store


# --------------------------------------------------------------------------- #
# 1. store — the atomic after-turn claim
# --------------------------------------------------------------------------- #
def test_claim_after_turn_returns_the_switch_snapshot_exactly_once(tmp_path: Path) -> None:
    """A fresh arm yields one row-derived claim, keeps the expectation, then goes quiet."""
    with Store(tmp_path / "db") as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(
            SID,
            switch_requested_at=now_ms(),
            switch_config_dir="/target",
            switch_force=1,
            no_codex=True,
            switch_prompt="continue",
        )
        assert store.claim_after_turn(SID, now_ms(), 60_000) == (
            "switch",
            SwitchClaim(
                target="/target",
                force=True,
                no_codex=True,
                cwd="/repo",
                prompt="continue",
            ),
        )
        row = store.get(SID)
        assert row is not None
        # The timestamp is spent, but the target survives as the SessionStart expectation.
        assert (row.switch_requested_at, row.switch_config_dir, row.switch_force) == (
            0,
            "/target",
            0,
        )
        assert row.switch_prompt == ""  # spent with the claim, never fired twice
        assert store.claim_after_turn(SID, now_ms(), 60_000) == ("", None)


def test_claim_after_turn_clears_an_expired_arm_without_claiming_it(tmp_path: Path) -> None:
    """A stamp older than the TTL is wiped, never fired into a later unrelated turn."""
    with Store(tmp_path / "db") as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(
            SID, switch_requested_at=899, switch_config_dir="/target", switch_force=1
        )
        assert store.claim_after_turn(SID, 1000, 100) == ("", None)
        row = store.get(SID)
        assert row is not None
        assert (row.switch_requested_at, row.switch_config_dir, row.switch_force) == (0, "", 0)


def test_claim_after_turn_close_beats_switch_and_drops_every_switch_column(
    tmp_path: Path,
) -> None:
    """A tab about to close has nowhere to relaunch — the switch is dropped whole."""
    with Store(tmp_path / "db") as store:
        store.ensure(SID, cwd="/repo")
        armed_at = now_ms()
        token = store.arm_close(SID, armed_at)
        store.update_fields(
            SID,
            switch_requested_at=now_ms(),
            switch_config_dir="/target",
            switch_force=1,
            switch_prompt="continue",
        )
        assert store.claim_after_turn(SID, now_ms(), 60_000) == (
            "close",
            CloseClaim(armed_at=armed_at, token=token, bound=""),
        )
        row = store.get(SID)
        assert row is not None
        assert (row.switch_requested_at, row.switch_config_dir, row.switch_force) == (0, "", 0)
        assert row.switch_prompt == ""


def test_claim_after_turn_has_one_winner_across_two_connections(tmp_path: Path) -> None:
    """Two Store connections on one DB cannot both claim the same arm."""
    db = tmp_path / "db"
    first, second = Store(db), Store(db)
    try:
        first.ensure(SID, cwd="/repo")
        first.update_fields(SID, switch_requested_at=now_ms(), switch_config_dir="/target")
        results = [
            first.claim_after_turn(SID, now_ms(), 60_000),
            second.claim_after_turn(SID, now_ms(), 60_000),
        ]
        assert [kind for kind, _claim in results].count("switch") == 1
        assert sum(bool(kind) for kind, _claim in results) == 1
    finally:
        first.close()
        second.close()


def test_pop_switch_expectation_is_one_shot(tmp_path: Path) -> None:
    """The expected account is handed out once and cleared, so it cannot linger."""
    with Store(tmp_path / "db") as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(SID, switch_config_dir="/target")
        assert store.pop_switch_expectation(SID) == "/target"
        assert store.pop_switch_expectation(SID) == ""


# --------------------------------------------------------------------------- #
# 2. hooks — release-locks spawns the relauncher, SessionStart consumes the arm
# --------------------------------------------------------------------------- #
def _arm_switch(work: Path, *, force: int = 0, no_codex: bool = False, prompt: str = "") -> None:
    """Arm a fresh switch-after-turn for :data:`SID` in the default store."""
    with Store() as store:
        store.ensure(SID, cwd="/stored")
        store.update_fields(
            SID,
            switch_requested_at=now_ms(),
            switch_config_dir=str(work),
            switch_force=force,
            no_codex=no_codex,
            switch_prompt=prompt,
        )


def test_release_locks_spawns_one_switch_now_with_the_full_hook_evidence(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The armed switch spawns exactly one relauncher carrying argv for every launch fact."""
    private, work = two_accounts
    monkeypatch.setenv("ITERM_SESSION_ID", ITERM)
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setenv("CLAUDE_PID", str(PID))
    _arm_switch(work, force=1, no_codex=True)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"}) == 0
    assert calls == [
        [
            "switch-now",
            "--session",
            SID,
            "--iterm",
            ITERM,
            "--tmux-pane",
            "%7",
            "--config-dir",
            str(work),
            "--source-dir",
            str(private),
            "--cwd",
            "/payload",
            "--pid",
            str(PID),
            "--force",
            "--no-codex",
        ]
    ]
    assert hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"}) == 0
    assert len(calls) == 1  # the claim is one-shot: a second Stop spawns nothing


def test_release_locks_carries_the_claimed_prompt_into_the_relauncher(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An armed prompt travels in argv, so the resumed session submits it by itself."""
    _private, work = two_accounts
    _arm_switch(work, prompt="continue")
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"}) == 0
    argv = calls[0]
    assert argv[argv.index("--prompt") + 1] == "continue"


def test_release_locks_omits_the_prompt_flag_when_none_was_armed(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No armed prompt = no flag: the session lands idle exactly as it always did."""
    _private, work = two_accounts
    _arm_switch(work)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"})
    assert "--prompt" not in calls[0]


def test_release_locks_omits_force_no_codex_and_a_nonnumeric_pid(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unforced, codex-allowed arm and a junk ``$CLAUDE_PID`` add no flags."""
    _private, work = two_accounts
    monkeypatch.setenv("CLAUDE_PID", "not-a-pid")
    _arm_switch(work)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"})
    assert "--pid" not in calls[0]
    assert "--force" not in calls[0]
    assert "--no-codex" not in calls[0]


def test_release_locks_spawns_only_close_now_when_both_are_armed(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a close armed alongside, no switch-now is spawned and the switch state dies."""
    _private, work = two_accounts
    _arm_switch(work, force=1)
    with Store() as store:
        store.update_fields(SID, close_requested_at=now_ms())
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": SID, "cwd": "/payload"})
    assert calls == [["close-now", "--session", SID, "--iterm", ""]]
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    assert (row.switch_requested_at, row.switch_config_dir, row.switch_force) == (0, "", 0)


@pytest.mark.parametrize("matching", [True, False])
def test_session_start_suppresses_the_heads_up_only_for_the_expected_account(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    """An intentional relaunch is silent; an unexpected account still gets the warning."""
    private, work = two_accounts
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    expected = work if matching else work.parent / ".claude-elsewhere"
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        # Stored account differs from the env account => ensure_current_session warns.
        store.update_fields(SID, config_dir=str(private), switch_config_dir=str(expected))
    emitted: list[tuple[str, str | None]] = []
    monkeypatch.setattr(hooks, "_emit_context", lambda event, text: emitted.append((event, text)))
    assert hooks.handle_session_start({"session_id": SID, "cwd": "/repo"}) == 0
    context = emitted[0][1] or ""
    assert ("Heads up" in context) is not matching
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.switch_config_dir == ""  # consumed either way


# --------------------------------------------------------------------------- #
# 3. cli — `ccc switch-account` arms only when every guard is satisfied
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("dotted", [False, True])
def test_switch_account_arms_the_target_and_pre_trusts_the_cwd(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    dotted: bool,
) -> None:
    """A clean in-session call stamps target + timestamp, no force, and trusts the cwd.

    ``dotted``: a cwd under ``~/.local/…`` lives in Claude's ``projects/`` folder with the dot
    as ``-``; the visibility check once munged only ``/`` and refused it as "cannot see".
    """
    _private, work = two_accounts
    if dotted:
        repo = tmp_path / ".local" / "repo"
        repo.mkdir(parents=True)
        monkeypatch.chdir(repo)
    cwd, trusted = _prepare_arm(monkeypatch, two_accounts)
    assert cli.main(["switch-account", "work", "-s", SID]) == 0
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    assert row.switch_requested_at > 0
    assert (row.switch_config_dir, row.switch_force) == (str(work), 0)
    assert trusted == [(str(work), cwd)]
    assert "armed:" in capsys.readouterr().out


def test_switch_account_force_records_the_flag(
    two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-f`` travels into the row so the relauncher inherits the decision."""
    _prepare_arm(monkeypatch, two_accounts)
    assert cli.main(["switch-account", "work", "-s", SID, "-f"]) == 0
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.switch_force == 1


@pytest.mark.parametrize(
    ("inside", "host", "want"),
    [
        (True, terminal.BACKEND_GHOSTTY, ""),  # a Ghostty tab inheriting $ITERM_SESSION_ID
        (False, terminal.BACKEND_GHOSTTY, ""),  # the row's stored UUID, Ghostty live
        (True, terminal.BACKEND_ITERM, ITERM),  # a real iTerm tab: unchanged
    ],
)
def test_switch_account_now_resolves_the_live_backend_before_an_iterm_hint(
    *,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    inside: bool,
    host: str,
    want: str,
) -> None:
    """``-N`` hands switch-now an iTerm id only while the session's live host is iTerm: a
    Ghostty session's stale env or stored id is dropped and its tty path is used."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    if inside:
        monkeypatch.chdir(repo)
        monkeypatch.setenv("ITERM_SESSION_ID", ITERM)
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private), inside=inside)
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: host)
    monkeypatch.setattr(terminal, "tty_input_target", lambda _p, _t: (host, "/dev/ttys009", ""))
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    assert cli.main(["switch-account", "work", "-s", SID, "-N"]) == 0
    assert len(calls) == 1
    argv = calls[0]
    assert argv[0] == "switch-now" and argv[argv.index("--iterm") + 1] == want


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], ""),  # the default is unchanged: a bare switch lands idle
        (["-p"], cli.SWITCH_CONTINUE_PROMPT),
        (["-p", "pick up the re-route"], "pick up the re-route"),
        (["-p", "-C"], ""),  # -C wins over -p whatever the order
        (["-C", "-p"], ""),
    ],
)
def test_switch_account_arms_the_prompt_the_flags_ask_for(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected: str,
) -> None:
    """``-p`` (bare = "continue") is stored for the relaunch; ``-C`` clears it."""
    _prepare_arm(monkeypatch, two_accounts)
    assert cli.main(["switch-account", "work", "-s", SID, *argv]) == 0
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.switch_prompt == expected


def test_switch_account_refuses_a_prompt_with_control_characters(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The resume is TYPED into a shell — a newline would submit the line early."""
    _prepare_arm(monkeypatch, two_accounts)
    assert cli.main(["switch-account", "work", "-s", SID, "-p", "go\nrm -rf /"]) == 1
    assert "control characters" in capsys.readouterr().err
    with Store() as store:
        row = store.get(SID)
    assert row is None or row.switch_requested_at == 0


def test_switch_account_undo_disarms_once_then_reports_nothing_armed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``-u`` clears an arm and a second ``-u`` fails loudly instead of pretending."""
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(
            SID,
            switch_requested_at=now_ms(),
            switch_config_dir="/target",
            switch_prompt="continue",
        )
    assert cli.main(["switch-account", "-u", "-s", SID]) == 0
    with Store() as store:
        row = store.get(SID)
    assert row is not None and (row.switch_requested_at, row.switch_config_dir) == (0, "")
    assert row.switch_prompt == ""
    assert cli.main(["switch-account", "-u", "-s", SID]) == 1
    assert "nothing armed" in capsys.readouterr().err


def test_switch_account_refuses_a_single_account_setup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With one configured account there is nothing to switch to."""
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "only one Claude account" in capsys.readouterr().err


def test_switch_account_refuses_an_unknown_label(
    two_accounts: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """An unconfigured label names no config dir, so nothing can be armed."""
    assert cli.main(["switch-account", "nope", "-s", SID]) == 1
    assert "unknown account" in capsys.readouterr().err


def test_switch_account_refuses_the_account_it_already_bills(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Relaunching onto the current seat would change nothing but cost a turn."""
    _private, work = two_accounts
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    _prepare_arm(monkeypatch, two_accounts, live=_live(os.getcwd(), work))
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "already bills" in capsys.readouterr().err


def test_switch_account_refuses_a_headless_entrypoint_and_arms_nothing(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A ``claude -p`` run is no interactive tab to relaunch — refuse before any write."""
    _prepare_arm(monkeypatch, two_accounts)
    monkeypatch.setenv("CCC_INTERNAL", "1")
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "nothing armed" in capsys.readouterr().err
    with Store() as store:
        assert store.get(SID) is None


def test_switch_account_requires_the_transcript_under_the_targets_own_project_path(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A transcript only the SOURCE account can see would resume into 'No conversation found'."""
    _private, work = two_accounts
    cwd, _trusted = _prepare_arm(monkeypatch, two_accounts)
    _transcript(work, cwd).unlink()
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "cannot see" in capsys.readouterr().err


def test_switch_account_refuses_when_the_shell_belongs_to_another_session(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An arm fires from its own Stop hooks, so it must be issued from inside that session."""
    _prepare_arm(monkeypatch, two_accounts)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "belongs to session" in capsys.readouterr().err


@pytest.mark.parametrize("registry", ["raises", "two-alive", "none-alive"])
def test_switch_account_fails_closed_on_an_unusable_registry(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registry: str,
) -> None:
    """Unreadable, ambiguous and empty registries all refuse rather than guess a process."""
    private, _work = two_accounts
    _prepare_arm(monkeypatch, two_accounts)
    cwd = os.getcwd()
    if registry == "raises":

        def discover(_self: object) -> list[LiveSession]:
            raise OSError("registry unreadable")

    elif registry == "two-alive":

        def discover(_self: object) -> list[LiveSession]:
            return [_live(cwd, private, pid=1), _live(cwd, private, pid=2)]

    else:

        def discover(_self: object) -> list[LiveSession]:
            return []

    monkeypatch.setattr(cli.ClaudeAdapter, "discover", discover)
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    expected = {
        "raises": "could not read",
        "two-alive": "live under two Claude accounts",
        "none-alive": "not a live session",
    }[registry]
    assert expected in capsys.readouterr().err


def test_switch_account_refuses_a_pid_that_disagrees_with_the_registry(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A ``$CLAUDE_PID`` other than the registry's would target the wrong process."""
    _prepare_arm(monkeypatch, two_accounts)
    monkeypatch.setenv("CLAUDE_PID", "9999")
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert f"registry lists pid {PID}" in capsys.readouterr().err


def test_switch_account_refuses_when_the_registry_account_differs_from_the_env(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A registry seat that contradicts ``$CLAUDE_CONFIG_DIR`` makes billing unknowable."""
    other = tmp_path / ".claude-third"
    other.mkdir()
    _prepare_arm(monkeypatch, two_accounts, live=_live(os.getcwd(), other))
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    assert "the registry says" in capsys.readouterr().err


def test_switch_account_refuses_background_work_unless_forced(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """In-flight background work would die unreported — it takes an explicit ``--force``."""
    _prepare_arm(monkeypatch, two_accounts)
    monkeypatch.setattr(cli, "_background_work", lambda *_args, **_kwargs: ["a subagent"])
    assert cli.main(["switch-account", "work", "-s", SID]) == 1
    err = capsys.readouterr().err
    assert "a subagent" in err and "--force" in err
    with Store() as store:
        assert store.get(SID) is None
    assert cli.main(["switch-account", "work", "-s", SID, "-f"]) == 0
    assert "warning (--force)" in capsys.readouterr().err


def test_background_work_reports_the_in_process_subagent_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-process Agent-tool subagent vetoes on the store counter alone.

    It runs INSIDE the session's process (no child ``claude``, no background shell) and
    its ``async_launched`` record can reach the transcript after this check reads it —
    the SubagentStart/SubagentStop count is the only evidence there is.
    """
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {})
    adapter = claude_adapter.ClaudeAdapter()
    transcript = _jsonl(tmp_path / f"{SID}.jsonl")  # readable, nothing pending
    assert not cli._background_work(adapter, 0, transcript)
    assert not cli._background_work(adapter, 0, transcript, active_subagents=0)
    reasons = cli._background_work(adapter, 0, transcript, active_subagents=2)
    assert reasons == [
        "2 in-process subagent(s) still running (SubagentStart/SubagentStop counter)"
    ]
