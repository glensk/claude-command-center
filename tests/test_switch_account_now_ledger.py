"""Account switch: ``switch-now`` input ledger, Ghostty and tmux delivery."""

from __future__ import annotations

from pathlib import Path

import pytest
from switchnowstub import TTY, _input_rows, _prepare_now
from switchstub import (
    SID,
)

from command_center import cli, config, terminal

# ------------------------------------------------------------- input ledger (tp#2170 P9)


def test_switch_now_ledgers_the_prompt_before_typing_it(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P9: one ``switch_resume`` / ``automation`` row of the ``--prompt`` value, written
    before the relaunch is typed; no column or log line carries the text."""
    from command_center.input_ledger import content_sha

    _private, work = two_accounts
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "pick up the quokka re-route"
    seen: list[int] = []

    def _type_iterm(sid: str, text: str) -> bool:
        seen.append(len(_input_rows()))
        env.typed["iterm"].append((sid, text))
        return True

    monkeypatch.setattr(terminal, "type_into_iterm_session", _type_iterm)
    assert cli.cmd_switch_now(env.args) == 0
    assert seen == [1]
    (row,) = _input_rows()
    assert (row["kind"], row["origin"], row["state"]) == ("switch_resume", "automation", "pending")
    assert row["session_id"] == SID and row["content_sha"] == content_sha(env.args.prompt)
    assert row["alt_sha"] == "" and row["config_dir"] == str(work)
    assert row["cwd"] == env.args.cwd and str(row["transcript_path"]).endswith(f"{SID}.jsonl")
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    for blob in [*map(str, row.values()), log, capsys.readouterr().err]:
        assert "quokka" not in blob


def test_switch_now_without_a_prompt_writes_no_ledger_row(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P9: an empty ``--prompt`` types no prompt, so it leaves no row."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = ""
    assert cli.cmd_switch_now(env.args) == 0
    assert env.typed["iterm"] and not _input_rows()


def test_switch_now_typing_failure_marks_the_ledger_row_failed(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P9: a relaunch that could not be typed marks its row ``failed`` (a reason code)."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "pick up the quokka re-route"
    monkeypatch.setattr(terminal, "type_into_iterm_session", lambda _sid, _text: False)
    assert cli.cmd_switch_now(env.args) == 1
    (row,) = _input_rows()
    assert (row["kind"], row["state"], row["reason"]) == ("switch_resume", "failed", "not_typed")


@pytest.mark.parametrize(
    ("outcome", "rc", "state", "reason"),
    [
        ("delivered", 0, "pending", ""),
        ("refused", 1, "failed", "not_typed"),
        ("partial", 1, "pending", ""),
        ("uncertain", 1, "pending", ""),
    ],
)
def test_switch_now_types_a_ghostty_tab_despite_a_stale_iterm_hint_and_keeps_its_outcome(
    *,
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    rc: int,
    state: str,
    reason: str,
) -> None:
    """A Ghostty tab inheriting ``$ITERM_SESSION_ID`` is typed into by its tty, never the
    stale iTerm id; only a definite ``refused`` marks the ledger row ``not_typed``, and a
    ``partial`` / ``uncertain`` relaunch is never typed a second time."""
    from command_center import termopen

    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "pick up the quokka re-route"
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: terminal.BACKEND_GHOSTTY)
    monkeypatch.setattr(terminal, "tty_input_target", lambda _p, _t: ("ghostty", TTY, ""))
    lines: list[tuple[str, str, str]] = []

    def _type_line(backend: str, tty: str, text: str, **_kw: object) -> termopen.DriveResult:
        lines.append((backend, tty, text))
        return termopen.DriveResult(outcome)

    monkeypatch.setattr(terminal, "term_type_line", _type_line)
    assert cli.cmd_switch_now(env.args) == rc
    assert not env.typed["iterm"] and len(lines) == 1 and lines[0][:2] == ("ghostty", TTY)
    (row,) = _input_rows()
    assert (row["state"], row["reason"]) == (state, reason)


def test_switch_now_refused_before_typing_writes_no_ledger_row(
    tmp_path: Path,
    two_accounts: tuple[Path, Path],  # pylint: disable=redefined-outer-name
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P9: a guard that aborts before the typing step writes no row at all."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.prompt = "pick up the quokka re-route"
    monkeypatch.setattr(terminal, "tty_ready_for_input", lambda *_args: False)
    assert cli.cmd_switch_now(env.args) == 1
    assert not _input_rows()


def test_switch_now_uses_tmux_send_keys_and_requires_pane_ancestry(
    tmp_path: Path, two_accounts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside tmux the relaunch goes through send-keys, and only into the pane that owns it."""
    env = _prepare_now(tmp_path, monkeypatch, two_accounts)
    env.args.tmux_pane = "%7"
    assert cli.cmd_switch_now(env.args) == 0
    assert env.typed["tmux"] and not env.typed["iterm"]
    assert env.typed["tmux"][0][0] == "%7"

    other = _prepare_now(tmp_path, monkeypatch, two_accounts)
    other.args.tmux_pane = "%7"
    monkeypatch.setattr(terminal, "pid_descends_from", lambda *_args: False)
    assert cli.cmd_switch_now(other.args) == 1
    assert not other.kill.signals
    assert other.typed == {"iterm": [], "tmux": []}
