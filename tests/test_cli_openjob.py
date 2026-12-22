"""CLI handler tests: the ``open-job`` rung (tp#90) and the B9 strip-aim run."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from clistub import _b5_home, _stub_open_tab

from command_center import cli, models
from command_center.store import Store


# ----------------------------- open-job rung (tp#90) ----------------------------- #
def _draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(session_id, "/Users/x/repo", "Migrate tickets")
    store.close()


def test_open_job_json_is_one_line_naming_the_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-json")
    _stub_open_tab(monkeypatch, launcher="iterm_api")
    assert cmd_open_job(argparse.Namespace(session_id="job-json", json=True)) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    reply = json.loads(lines[0])
    assert reply == {
        "version": 3,
        "session_id": "job-json",
        "launcher": "iterm_api",
        "backend": "iterm",
        "outcome": "created",
        "request_id": "",
    }
    assert "tmux" not in reply  # only a tmux landing carries the tmux object


@pytest.mark.parametrize("uncertain", [False, True])
def test_open_job_json_ghostty_landing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    uncertain: bool,
) -> None:
    """tp#3396 B3 (D9): a Ghostty landing is ``"launcher": "ghostty"`` (an open enum),
    confirmed or not; tp#3467 B6 serialises the uncertainty as ``outcome`` (exit 0 either
    way: an uncertain tab may exist, so nobody may launch again)."""
    import json

    from command_center import terminal
    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-ghostty")
    landed = terminal.LaunchOutcome("ghostty", uncertain=uncertain, terminal_id="T-1")
    _stub_open_tab(monkeypatch, launcher=landed)
    assert cmd_open_job(argparse.Namespace(session_id="job-ghostty", json=True)) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "version": 3,
        "session_id": "job-ghostty",
        "launcher": "ghostty",
        "backend": "ghostty",
        "outcome": "uncertain" if uncertain else "created",
        "request_id": "",
    }
    assert captured.err == ""  # a Ghostty tab is no degraded landing
    assert cmd_open_job(argparse.Namespace(session_id="job-ghostty", json=False)) == 0
    line = capsys.readouterr().out
    assert "Ghostty tab" in line and ("probably" in line) is uncertain


def test_open_job_help_lists_ghostty(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["open-job", "-h"])
    assert "iterm_api | ghostty | term-open | tmux" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(("argv", "mode"), [(["-B"], "1"), (["--background"], "1"), ([], "0")])
def test_open_job_background_flag_sets_the_launch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], mode: str
) -> None:
    """``-B/--background`` puts ``TERM_OPEN_BACKGROUND=1`` in place for the launch; the
    default leaves the calling environment as it was."""
    import os

    from command_center import terminal

    _draft(tmp_path, monkeypatch, "job-bg")
    monkeypatch.setenv(terminal.TERM_OPEN_BACKGROUND_ENV, "0")  # restored after the test
    seen: list[str] = []

    def _fake(session_id: str, force: bool = False, auto: bool = False) -> str:
        del session_id, force, auto
        seen.append(os.environ.get(terminal.TERM_OPEN_BACKGROUND_ENV, ""))
        return "ghostty"

    monkeypatch.setattr("command_center.terminal.start_job_launch", _fake)
    args = cli.build_parser().parse_args(["open-job", "job-bg", *argv])
    assert cli.cmd_open_job(args) == 0
    assert seen == [mode]


def test_open_job_json_tmux_landing_carries_attach_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#906/tp#896: a tmux landing names session/window/pane and a runnable attach argv."""
    import json

    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-tmux-json")
    _stub_open_tab(monkeypatch, launcher="tmux")
    monkeypatch.setattr("command_center.terminal.degraded_launch_warning", lambda _l: "")
    looked_up: list[str] = []

    def _fake_pane(session_id: str) -> tuple[str, str] | None:
        looked_up.append(session_id)
        return ("ccc:7", "%12")

    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", _fake_pane)
    assert cmd_open_job(argparse.Namespace(session_id="job-tmux-json", json=True)) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    reply = json.loads(lines[0])
    assert looked_up == ["job-tmux-json"]
    assert reply == {
        "version": 3,
        "session_id": "job-tmux-json",
        "launcher": "tmux",
        "backend": "tmux",
        "outcome": "created",
        "request_id": "",
        "tmux": {
            "session": "ccc",
            "window": 7,
            "pane": "%12",
            "attach_argv": ["tmux", "attach", "-t", "ccc:7"],
        },
    }


def test_open_job_json_tmux_pane_not_located_is_null_and_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job launched but its pane never showed up: ``tmux: null``, exit status unchanged."""
    import json

    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-tmux-lost")
    _stub_open_tab(monkeypatch, launcher="tmux")
    monkeypatch.setattr("command_center.terminal.degraded_launch_warning", lambda _l: "")
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr("command_center.terminal.TMUX_LOCATE_WAIT_S", 0.0)
    assert cmd_open_job(argparse.Namespace(session_id="job-tmux-lost", json=True)) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["version"] == 3
    assert "tmux" in reply and reply["tmux"] is None


def test_tmux_landing_polls_until_the_pane_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    """``start-job`` execs claude after its own startup: the locator retries within its budget."""
    from command_center import terminal

    answers: list[tuple[str, str] | None] = [None, None, ("work:3", "%40")]
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _s: answers.pop(0))
    monkeypatch.setattr("command_center.terminal.TMUX_LOCATE_POLL_S", 0.0)
    landing = terminal.tmux_landing("sid-1", wait_s=30.0)
    assert landing is not None
    assert landing["attach_argv"] == ["tmux", "attach", "-t", "work:3"]
    assert (landing["session"], landing["window"], landing["pane"]) == ("work", 3, "%40")
    assert not answers


def test_open_job_tmux_landing_exits_zero_names_tmux_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-tmux")
    _stub_open_tab(monkeypatch, launcher="tmux")
    monkeypatch.setattr(
        "command_center.terminal.degraded_launch_warning",
        lambda launcher: "warning: no iTerm2 tab" if launcher == "tmux" else "",
    )
    assert cmd_open_job(argparse.Namespace(session_id="job-tmux", json=False)) == 0
    captured = capsys.readouterr()
    assert "NOT an iTerm2 tab" in captured.out  # the job runs, but nobody is looking at it
    assert captured.err.startswith("warning:")


def test_open_job_nothing_launched_is_exit_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from command_center import terminal
    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-none")
    _stub_open_tab(monkeypatch, launcher=terminal.LaunchOutcome("", reason="no osascript"))
    assert cmd_open_job(argparse.Namespace(session_id="job-none", json=True)) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {  # tp#3467 B6: a refusal is a contract line too
        "version": 3,
        "session_id": "job-none",
        "launcher": "",
        "backend": "",
        "outcome": "refused",
        "request_id": "",
        "reason": "no osascript",
    }
    assert "could not open a terminal tab" in captured.err


def test_open_job_json_term_open_fallback_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#3467 B6: a term-open launch reports the terminal that actually hosts the tab (a
    Terminal.app fallback included) and the request id the surface carries."""
    import json

    from command_center import terminal
    from command_center.cli import cmd_open_job

    _draft(tmp_path, monkeypatch, "job-to")
    landed = terminal.LaunchOutcome("term-open", backend="terminal", request_id="r-1")
    _stub_open_tab(monkeypatch, launcher=landed)
    assert cmd_open_job(argparse.Namespace(session_id="job-to", json=True)) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "version": 3,
        "session_id": "job-to",
        "launcher": "term-open",
        "backend": "terminal",
        "outcome": "created",
        "request_id": "r-1",
    }
    assert captured.err == ""
    assert cmd_open_job(argparse.Namespace(session_id="job-to", json=False)) == 0
    assert "Terminal.app" in capsys.readouterr().out


def test_terminal_probe_json_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from command_center.cli import cmd_terminal_probe

    monkeypatch.setattr("command_center.terminal.degraded_launch_warning", lambda _l: "")
    monkeypatch.setattr(
        "command_center.terminal.probe_launch",
        lambda: ("CCC-TERMINAL-PROBE abc123def456", "iterm_applescript"),
    )
    assert cmd_terminal_probe(argparse.Namespace(json=True)) == 0
    assert json.loads(capsys.readouterr().out) == {
        "version": 1,
        "launcher": "iterm_applescript",
        "backend": "iterm",
        "outcome": "created",
        "request_id": "",
        "marker": "CCC-TERMINAL-PROBE abc123def456",
    }
    monkeypatch.setattr(
        "command_center.terminal.probe_launch", lambda: ("CCC-TERMINAL-PROBE abc123def456", "")
    )
    assert cmd_terminal_probe(argparse.Namespace(json=True)) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["launcher"] == ""
    assert "nothing launched" in captured.err


def test_open_job_and_terminal_probe_parsers_take_json() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["open-job", "-j", "abc"]).json is True
    assert parser.parse_args(["terminal-probe", "--json"]).json is True
    assert parser.parse_args(["terminal-probe"]).func.__name__ == "cmd_terminal_probe"


def test_new_job_offers_and_defaults_to_opus_never_fable() -> None:
    """tp#392 D8: `new-job -O/-E` no longer offers Fable; stored fable rows still launch."""
    parser = cli.build_parser()
    args = parser.parse_args(["new-job", "--aim", "x"])
    assert (args.overseer, args.executor) == ("opus", "opus")
    with pytest.raises(SystemExit):
        parser.parse_args(["new-job", "--aim", "x", "-O", "fable-5"])
    assert "fable-5" not in models.NEW_JOB_LLM_CHOICES
    assert "opus-5" not in models.NEW_JOB_LLM_CHOICES  # tp#2032: retired like fable-5
    assert "opus-5.5" not in models.NEW_JOB_LLM_CHOICES  # pinned 5.5 retired: opus floats
    assert "fable-5" not in models.LLM_CHOICES
    assert "fable-5" not in models.LLM_MODEL_IDS
    assert "fable-5" not in models.LLM_AGENT_ALIAS
    assert parser.parse_args(["new-job", "--aim", "x", "-O", "fable-5.2"]).overseer == "fable-5.2"


def test_exec_in_restores_cwd_when_the_exec_does_not_happen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#689: the chdir into the session's cwd must not outlive a launch that failed."""
    target = tmp_path / "session-cwd"
    target.mkdir()
    before = Path.cwd()
    seen: list[Path] = []

    def boom(_file: str, _argv: list[str]) -> None:
        seen.append(Path.cwd())
        raise OSError("no claude on PATH")

    monkeypatch.setattr("command_center.cli.os.execvp", boom)
    with pytest.raises(OSError, match="no claude"):
        cli._exec_in(str(target), ["claude"])
    assert seen == [target.resolve()]  # the exec itself ran from the session's cwd
    assert Path.cwd() == before
    # A mocked exec that RETURNS (what the command tests do) restores it too.
    monkeypatch.setattr("command_center.cli.os.execvp", lambda _f, _a: None)
    cli._exec_in(str(target), ["claude"])
    assert Path.cwd() == before
    # strict (fire-await): a missing cwd raises instead of launching from the wrong dir.
    with pytest.raises(OSError):
        cli._exec_in(str(tmp_path / "gone"), ["claude"], strict=True)
    assert Path.cwd() == before


def test_start_job_failed_exec_leaves_caller_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#689: an in-process ``cmd_start_job`` whose exec fails keeps the caller's cwd."""
    from command_center.cli import cmd_start_job

    job_cwd = tmp_path / "job-cwd"
    job_cwd.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-y", str(job_cwd), "Do the thing", prompt="run it")
    store.close()
    before = Path.cwd()
    seen: list[Path] = []

    def boom(_file: str, _argv: list[str]) -> None:
        seen.append(Path.cwd())
        raise OSError("no claude on PATH")

    monkeypatch.setattr("command_center.cli.os.execvp", boom)
    assert cmd_start_job(argparse.Namespace(session_id="job-y")) == 1
    assert seen == [job_cwd.resolve()]
    assert Path.cwd() == before


# ---- B9 (tp#1566): ccc strip-aim-runs — the one-time cleanup of tracker-written runs ------


def _b9_seed(db: Path) -> None:
    """Five sessions: a run to strip, a run-only AIM, plain words, a done and an archived one."""
    with Store(db) as store:
        for sid, aim in (
            ("aaaa1111-strip", "fix decide: tp#7, #8"),
            ("bbbb2222-runonly", "tp#5"),
            ("cccc3333-plain", "plain words"),
            ("dddd4444-done", "finished thing: tp#9"),
            ("eeee5555-archived", "archived thing: tp#10"),
        ):
            store.ensure(sid, cwd="/repo")
            store.set_aim(sid, aim, set_by=None)  # the old tracker rewrite: unstamped
        store.set_subgoals("aaaa1111-strip", ["derived step"], source="auto")
        store.update_fields(
            "aaaa1111-strip",
            aim_met=True,
            context_offset=99,
            aim_score=61,
            aim_prev="fix decide",
        )
        store.update_fields("dddd4444-done", done=True)
        store.update_fields("eeee5555-archived", archived=True)


def _b9_snapshot(db: Path) -> dict[str, tuple[object, ...]]:
    with Store(db) as store:
        return {
            s.session_id: (
                s.aim,
                s.aim_met,
                s.context_offset,
                s.aim_score,
                s.aim_prev,
                len(store.list_aim_history(s.session_id)),
                len(store.list_subgoals(s.session_id)),
            )
            for s in store.list_sessions(include_archived=True)
        }


def test_b9_strip_aim_runs_dry_run_lists_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-n`` prints id8, old and new AIM per session and leaves the store untouched."""
    db = _b5_home(tmp_path, monkeypatch)
    _b9_seed(db)
    before = _b9_snapshot(db)
    capsys.readouterr()
    assert cli.main(["strip-aim-runs", "-a", "-n"]) == 0
    out = capsys.readouterr().out
    assert "strip     aaaa1111  old: fix decide: tp#7, #8" in out
    assert "new: fix decide" in out
    assert "run-only  bbbb2222  tp#5  (untouched)" in out
    assert "cccc3333" not in out
    assert "dddd4444" not in out and "eeee5555" not in out
    assert "would strip 1 AIM; 1 run-only left untouched" in out
    assert "dry run: nothing written" in out
    assert _b9_snapshot(db) == before


def test_b9_strip_aim_runs_all_keeps_words_and_stamps_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-a`` keeps the words, stamps ``tool``, resets nothing; run-only/done/archived stay."""
    db = _b5_home(tmp_path, monkeypatch)
    _b9_seed(db)
    before = _b9_snapshot(db)
    assert cli.main(["strip-aim-runs", "--all"]) == 0
    assert "stripped 1 AIM;" in capsys.readouterr().out
    after = _b9_snapshot(db)
    # Only the stripped session changed: its text and one more history row.
    assert after["aaaa1111-strip"] == ("fix decide", True, 99, 61, "fix decide", 2, 1)
    assert before["aaaa1111-strip"][1:5] == after["aaaa1111-strip"][1:5]
    for sid in (
        "bbbb2222-runonly",
        "cccc3333-plain",
        "dddd4444-done",
        "eeee5555-archived",
    ):
        assert after[sid] == before[sid], sid
    with Store(db) as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history("aaaa1111-strip")] == [
            ("fix decide: tp#7, #8", None),
            ("fix decide", "tool"),
        ]
        assert [g.source for g in store.list_subgoals("aaaa1111-strip")] == ["auto"]
    # A second run finds nothing left to strip.
    assert cli.main(["strip-aim-runs", "-a"]) == 0
    assert "stripped 0 AIMs;" in capsys.readouterr().out
    assert _b9_snapshot(db) == after


def test_b9_strip_aim_runs_one_session_and_scope_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-s`` touches only that session (a done one is skipped); -a / -s are required."""
    db = _b5_home(tmp_path, monkeypatch)
    _b9_seed(db)
    before = _b9_snapshot(db)
    assert cli.main(["strip-aim-runs", "-s", "dddd4444-done"]) == 0
    assert "1 archived/done skipped" in capsys.readouterr().out
    assert _b9_snapshot(db) == before
    assert cli.main(["strip-aim-runs", "-s", "aaaa1111-strip"]) == 0
    with Store(db) as store:
        session = store.get("aaaa1111-strip")
    assert session is not None and session.aim == "fix decide"
    assert cli.main(["strip-aim-runs", "-s", "nope"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["strip-aim-runs", "-n"])
    with pytest.raises(SystemExit):
        cli.main(["strip-aim-runs", "-a", "-s", "aaaa1111-strip"])
