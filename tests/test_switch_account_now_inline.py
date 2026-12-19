"""Account switch: ``-N`` from a slash command's inline expansion."""

from __future__ import annotations

from pathlib import Path

import pytest
from switchnowstub import (
    _ASSISTANT_TEXT,
    _ATTACHMENT,
    _COMMAND,
    _LOCAL_ERR,
    _PROMPT,
    _TOOL_RESULT,
    _TOOL_USE,
    _write_records,
)
from switchstub import (
    ITERM,
    SID,
    _live,
    _prepare_arm,
    _recorder,
    _tab_row,
    _transcript,
)

from command_center import cli

# --------------------------------------------------------------------------- #
# 8. `-N` from a slash command's inline expansion: busy-by-this-prompt and -c
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([_PROMPT, _ASSISTANT_TEXT], False),  # a finished turn
        ([_PROMPT, _ASSISTANT_TEXT, _ATTACHMENT, _ATTACHMENT], False),  # resume attachments
        ([_PROMPT, _ASSISTANT_TEXT, _COMMAND, _LOCAL_ERR], False),  # a cancelled expansion
        ([_PROMPT, _TOOL_USE], True),  # a tool is executing
        ([_PROMPT, _TOOL_USE, _TOOL_RESULT], True),  # model generating after a result
        ([_PROMPT, _TOOL_USE, _TOOL_RESULT, _ASSISTANT_TEXT], False),
        ([_ASSISTANT_TEXT, _PROMPT], True),  # an unanswered prompt
    ],
)
def test_transcript_turn_in_flight_reads_tool_calls_and_unanswered_prompts(
    tmp_path: Path, records: list[dict[str, object]], expected: bool
) -> None:
    """A pending tool_use or a bare prompt means a turn is running; finished turns, resume
    attachments and cancelled-expansion records do not."""
    from command_center.adapters.claude import transcript_turn_in_flight

    path = tmp_path / "t.jsonl"
    _write_records(path, *records)
    assert transcript_turn_in_flight(path) is expected


def test_transcript_turn_in_flight_is_unknown_on_broken_files(tmp_path: Path) -> None:
    """Unreadable or unparsable transcripts answer None — callers treat unknown as in flight."""
    from command_center.adapters.claude import transcript_turn_in_flight

    broken = tmp_path / "broken.jsonl"
    broken.write_text('{"type": "user"\n', encoding="utf-8")
    assert transcript_turn_in_flight(broken) is None
    assert transcript_turn_in_flight(tmp_path / "missing.jsonl") is None


@pytest.mark.parametrize(
    ("busy_age_ms", "records", "allowed"),
    [
        (500, [_PROMPT, _ASSISTANT_TEXT], True),  # busy stamped by this very prompt
        (500, [_PROMPT, _ASSISTANT_TEXT, _ATTACHMENT], True),  # right after a resume
        (500, [_PROMPT, _TOOL_USE], False),  # a tool is running
        (60_000, [_PROMPT, _ASSISTANT_TEXT], False),  # busy for a minute: a real turn
    ],
)
def test_switch_account_now_tolerates_busy_raised_by_the_prompt_being_expanded(
    *,
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    busy_age_ms: int,
    records: list[dict[str, object]],
    allowed: bool,
) -> None:
    """Inside the session, a seconds-old registry 'busy' with no turn visible in the
    transcript is the prompt being expanded — not a turn in flight; anything else refuses."""
    from command_center.models import now_ms as _now

    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    monkeypatch.chdir(repo)  # inside the session: the command's own cwd IS the session cwd
    monkeypatch.setenv("ITERM_SESSION_ID", ITERM)  # …and its tab id is in the env
    _prepare_arm(
        monkeypatch,
        two_accounts,
        live=_live(str(repo), private, status="busy", status_updated_at=_now() - busy_age_ms),
    )
    _write_records(_transcript(private, str(repo)), *records)
    monkeypatch.setattr(cli.ClaudeAdapter, "is_halted", lambda _self, _cwd, _sid: False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    rc = cli.main(["switch-account", "work", "-s", SID, "-N"])
    err = capsys.readouterr().err
    assert (rc, len(calls)) == ((0, 1) if allowed else (1, 0)), err
    if not allowed:
        assert "mid-turn" in err


def test_switch_account_now_cancel_prompt_exits_nonzero_after_spawning(
    two_accounts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``-N -c`` spawns the relauncher, then exits 1 on purpose so Claude Code cancels the
    prompt — the status goes to stderr, where the cancelled-prompt notice shows it."""
    private, _work = two_accounts
    repo = _tab_row(tmp_path / "repo")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("ITERM_SESSION_ID", ITERM)
    _prepare_arm(monkeypatch, two_accounts, live=_live(str(repo), private))
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    rc = cli.main(["switch-account", "work", "-s", SID, "-N", "-c"])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert len(calls) == 1 and calls[0][0] == "switch-now", err
    assert "relaunching now" in err and "cancelled on purpose" in err
