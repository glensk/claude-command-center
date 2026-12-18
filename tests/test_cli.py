"""CLI handler tests — sub-goal checking is session-scoped by position, not global DB id.

Regression guard: `ccc check <n>` must tick the *n*-th sub-goal of the resolved
session, never a global DB id that may belong to a different session sharing the
working directory.
"""

# pylint: disable=too-many-lines  # one module covers every CLI handler
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from command_center import cli, models
from command_center.cli import cmd_check, cmd_jobs, cmd_new_job, cmd_resume, cmd_subgoals
from command_center.models import CloseClaim
from command_center.store import Store


def _args(position: int, session: str, uncheck: bool = False) -> argparse.Namespace:
    return argparse.Namespace(position=position, session=session, uncheck=uncheck)


def _seed_two_sessions(home: Path) -> Store:
    """Two sessions, each with two sub-goals, so their DB ids interleave across sessions."""
    store = Store(home / "command-center" / "state.db")
    store.ensure("sess-a", cwd="/repo")
    store.set_subgoals("sess-a", ["a-one", "a-two"])
    store.ensure("sess-b", cwd="/repo")  # same cwd — the exact concurrent-session hazard
    store.set_subgoals("sess-b", ["b-one", "b-two"])
    return store


def test_new_job_creates_draft_and_jobs_lists_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr("command_center.cli.config.load_config", _no_score_cfg)
    args = argparse.Namespace(
        aim="Migrate Zendesk tickets to Zoho Desk",
        prompt="move my zendesk tickets to zoho",
        cwd="/repo/sdsc/zoho",
        deadline=None,
    )
    assert cmd_new_job(args) == 0
    out = capsys.readouterr().out
    assert "future job created" in out

    with Store(tmp_path / "command-center" / "state.db") as store:
        drafts = [s for s in store.list_sessions() if s.draft]
        assert len(drafts) == 1
        assert drafts[0].prompt == "move my zendesk tickets to zoho"
        assert drafts[0].aim == "Migrate Zendesk tickets to Zoho Desk"

    assert cmd_jobs(argparse.Namespace()) == 0
    assert "zoho" in capsys.readouterr().out


def test_tab_symbol_print_is_deterministic_and_no_iterm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc tab-symbol --print PATH` prints the deterministic per-repo emoji (the shell hook)."""
    from command_center import tabsymbol

    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    assert cli.main(["tab-symbol", "--print", "/Users/x/sdsc/runai-cscs"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == tabsymbol.symbol_for_repo("/Users/x/sdsc/runai-cscs")
    assert out in tabsymbol.PALETTE
    # Same path → same symbol on a second invocation.
    assert cli.main(["tab-symbol", "-p", "/Users/x/sdsc/runai-cscs"]) == 0
    assert capsys.readouterr().out.strip() == out


def test_tab_symbol_print_color_appends_style(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    assert cli.main(["tab-symbol", "-p", "-c", "/Users/x/repo"]) == 0
    out = capsys.readouterr().out.strip()
    assert len(out.split(" ")) == 2  # "<emoji> <color>"


def test_install_shell_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = tmp_path / ".zshrc"
    assert cli.main(["install-shell", "-s", "zsh", "-r", str(rc), "-n"]) == 0
    assert "# >>> ccc shell integration >>>" in capsys.readouterr().out
    assert not rc.exists()


def test_install_shell_install_and_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import shell_install

    monkeypatch.setattr(shell_install.shutil, "which", lambda _n: None)  # no PATH collision
    rc = tmp_path / ".zshrc"
    rc.write_text("export KEEP=1\n", encoding="utf-8")
    assert cli.main(["install-shell", "-s", "zsh", "-r", str(rc)]) == 0
    assert "_ccc_tab_badge" in rc.read_text(encoding="utf-8")
    assert cli.main(["install-shell", "-s", "zsh", "-r", str(rc), "-u"]) == 0
    text = rc.read_text(encoding="utf-8")
    assert "# >>> ccc shell integration >>>" not in text
    assert "export KEEP=1" in text


def test_toggle_idle_cli_flips_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc toggle-idle` (and -n/--on, -f/--off) drive agentPushNotifEnabled in settings.json."""
    from command_center import idlenotify

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"agentPushNotifEnabled": true}\n', encoding="utf-8")

    assert cli.main(["toggle-idle"]) == 0  # toggles → OFF
    assert idlenotify.is_enabled() is False
    assert "OFF" in capsys.readouterr().out

    assert cli.main(["toggle-idle", "-n"]) == 0  # force ON
    assert idlenotify.is_enabled() is True

    assert cli.main(["toggle-idle", "--off"]) == 0  # force OFF
    assert idlenotify.is_enabled() is False


def test_resume_without_transcript_errors_and_does_not_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A parked row with no `<id>.jsonl` can't be resumed — report it, never exec claude."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("dead-sess", cwd="/repo")
    store.close()

    def _boom(*_a: object, **_k: object) -> None:  # execvp must never be reached
        raise AssertionError("os.execvp should not run when no transcript exists")

    monkeypatch.setattr("command_center.cli.os.execvp", _boom)
    assert cmd_resume(argparse.Namespace(session_id="dead-sess")) == 1
    assert "no recorded conversation" in capsys.readouterr().err


def test_new_job_requires_an_aim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    args = argparse.Namespace(aim="  ", prompt=None, cwd="/repo", deadline=None)
    assert cmd_new_job(args) == 1
    assert "required" in capsys.readouterr().err


def test_score_aim_dry_run_reports_serving_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`score-aim --dry-run` JSON identifies the routed call."""
    import json

    from command_center import llm

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(llm, "run_model", lambda *_a, **_k: '{"score":70,"reason":"ok"}')
    args = argparse.Namespace(dry_run="ship rate-limit middleware", session=None)
    assert cli.cmd_score_aim(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["score"] == 70
    assert out["backend"] == "router"


def test_score_aim_dry_run_lexical_fallback_when_router_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every rung failing → the offline lexical estimate, tagged backend "lexical"."""
    import json

    from command_center import llm

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(llm, "run_model", lambda *_a, **_k: None)
    args = argparse.Namespace(dry_run="improve the thing", session=None)
    assert cli.cmd_score_aim(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["backend"] == "lexical"
    assert isinstance(out["score"], int)


def _no_score_cfg() -> object:
    cfg = type("Cfg", (), {})()
    cfg.aim_score_on_set = False  # don't spawn a detached scorer in the test
    cfg.future_files = False  # nor a detached sync-future
    cfg.job_account = ""  # route a new job to the default account (see routing.pick_job_account)
    cfg.shared_store_path = ""  # the shared thread store stays off (tp#2372 F3b)
    return cfg


class _StopExec(Exception):
    """Sentinel raised in place of os.execvp so the test can inspect the built argv."""


def _exec_stdin() -> str:
    """The first prompt start-job left on fd 0 for the exec'd claude (tp#1681 L23), or ""."""
    import os
    import stat

    info = os.fstat(0)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink:
        return ""
    return os.pread(0, info.st_size, 0).decode("utf-8")


def _start_job_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    overseer: str,
    executor: str,
    job_type: str = "claude",
    config_toml: str = "",
) -> list[str]:
    """Build a draft with the given models, run cmd_start_job, and capture the exec argv."""
    return _start_job_launch(
        tmp_path,
        monkeypatch,
        overseer=overseer,
        executor=executor,
        job_type=job_type,
        config_toml=config_toml,
    )[0]


def _start_job_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    overseer: str,
    executor: str,
    job_type: str = "claude",
    config_toml: str = "",
) -> tuple[list[str], str]:
    """``(argv, stdin prompt)`` of cmd_start_job's exec for a draft with the given models."""
    from command_center.cli import cmd_start_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    if config_toml:
        cfg_dir = tmp_path / "command-center"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.toml").write_text(config_toml, encoding="utf-8")
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress any detached ccc spawn
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        "job-x",
        "/no/such/dir",  # non-existent → os.chdir is skipped, no future_file → no sync
        "Do the thing",
        prompt="run it",
        job_type=job_type,
        llm_overseer=overseer,
        llm_exec=executor,
    )
    # update_fields deliberately bypasses choice validation, which lets this helper model
    # a legacy persisted row when a test passes a retired value.
    store.update_fields("job-x", llm_overseer=overseer, llm_exec=executor)
    store.close()

    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(session_id="job-x"))
    return captured["argv"], captured["stdin"][0]


def test_start_job_argv_default_models_no_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, stdin = _start_job_launch(tmp_path, monkeypatch, overseer="opus-4.8", executor="opus-4.8")
    # Runs on the overseer's model; equal exec/overseer → no delegation prefix. Effort is
    # always explicit (launch_effort default xhigh) so settings.json never decides it. The
    # prompt rides on stdin, never in argv (tp#1681 L23).
    assert argv == [
        "claude",
        "--model",
        "claude-opus-4-8",
        "--session-id",
        "job-x",
        "--effort",
        "xhigh",
    ]
    assert stdin == "run it"


def test_start_job_argv_delegates_when_exec_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, prompt = _start_job_launch(
        tmp_path, monkeypatch, overseer="opus-5.5", executor="sonnet-5"
    )
    assert argv == [
        "claude",
        "--model",
        "claude-opus-5-5",
        "--session-id",
        "job-x",
        "--effort",
        "xhigh",
    ]
    assert prompt.startswith("[orchestration] You are the overseer running as opus-5.")
    assert "model 'sonnet'" in prompt  # Agent-tool alias for the executor
    assert prompt.endswith("run it")


@pytest.mark.parametrize(
    ("executor", "named"),
    [("claude-sonnet-9-preview", "model 'sonnet'"), ("nova-12.5-preview", "nova-12.5-preview")],
)
def test_start_job_raw_executor_delegates_without_a_table_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executor: str, named: str
) -> None:
    """tp#2335: a raw executor id builds the delegation line (family alias, else the id)."""
    _argv, prompt = _start_job_launch(tmp_path, monkeypatch, overseer="opus-5.5", executor=executor)
    assert prompt.startswith("[orchestration] You are the overseer running as opus-5.5.")
    assert named in prompt and prompt.endswith("run it")


def test_start_job_raw_overseer_launches_on_its_own_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2335: a raw overseer id is the ``--model`` argument as one argv element."""
    argv, prompt = _start_job_launch(
        tmp_path, monkeypatch, overseer="claude-brand-new-9", executor="claude-brand-new-9"
    )
    assert argv[:3] == ["claude", "--model", "claude-brand-new-9"]
    assert "[orchestration]" not in prompt


def test_start_job_argv_codex_keeps_model_but_no_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, prompt = _start_job_launch(
        tmp_path, monkeypatch, overseer="opus-5.5", executor="opus-4.8", job_type="codex"
    )
    # --model still applies (Claude oversees), but a codex job gets no delegation prefix —
    # instead the job_launch_prefix routes it into /codex-implement-task-and-claude-review.
    assert argv[:3] == ["claude", "--model", "claude-opus-5-5"]
    assert "--" not in argv and "[orchestration]" not in prompt
    assert prompt.startswith("/codex-implement-task-and-claude-review ")


def test_start_job_legacy_fable_row_maps_once_to_opus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pre-retirement row never puts Fable in argv/delegation and warns only once."""
    argv = _start_job_argv(tmp_path, monkeypatch, overseer="fable-5", executor="fable-5")
    assert argv[:3] == ["claude", "--model", "claude-opus-5-5"]
    assert "fable" not in " ".join(argv).lower()
    assert "[orchestration]" not in argv[-1]
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        "notice: job job-x requested retired model fable-5; launching on opus-5.5 instead"
    ]


def test_start_job_legacy_opus5_row_launches_on_opus55(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2032: a stored opus-5 job (or relay successor draft) never launches claude-opus-5."""
    argv = _start_job_argv(tmp_path, monkeypatch, overseer="opus-5", executor="opus-5")
    assert argv[:3] == ["claude", "--model", "claude-opus-5-5"]
    assert "claude-opus-5" not in argv
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        "notice: job job-x requested retired model opus-5; launching on opus-5.5 instead"
    ]


def test_start_job_raw_retired_id_row_maps_with_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2036: a stored raw claude-opus-5 maps to opus-5.5 and says so once."""
    argv = _start_job_argv(
        tmp_path, monkeypatch, overseer="claude-opus-5", executor="claude-opus-5"
    )
    assert argv[:3] == ["claude", "--model", "claude-opus-5-5"]
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        "notice: job job-x requested retired model claude-opus-5; launching on opus-5.5 instead"
    ]


def test_start_job_effort_omitted_when_config_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # launch_effort = "" → no --effort flag; settings.json's effortLevel decides again.
    argv = _start_job_argv(
        tmp_path,
        monkeypatch,
        overseer="opus-4.8",
        executor="opus-4.8",
        config_toml='launch_effort = ""\n',
    )
    assert "--effort" not in argv


def test_start_job_invalid_launch_effort_ignored_loudly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An unknown level never reaches the claude CLI (which would refuse to launch) —
    # the flag is omitted and a warning names the valid levels.
    argv = _start_job_argv(
        tmp_path,
        monkeypatch,
        overseer="opus-4.8",
        executor="opus-4.8",
        config_toml='launch_effort = "banana"\n',
    )
    assert "--effort" not in argv
    assert "launch_effort" in capsys.readouterr().err


def test_check_is_scoped_to_the_named_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    _seed_two_sessions(tmp_path).close()

    # Checking position 1 of sess-b must tick b-one — NOT a-one (which owns DB id 1).
    assert cmd_check(_args(position=1, session="sess-b")) == 0

    with Store(tmp_path / "command-center" / "state.db") as store:
        a = {s.text: s.checked for s in store.list_subgoals("sess-a")}
        b = {s.text: s.checked for s in store.list_subgoals("sess-b")}
    assert b == {"b-one": True, "b-two": False}
    assert a == {"a-one": False, "a-two": False}  # the other session is untouched


def test_check_out_of_range_errors_and_mutates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    _seed_two_sessions(tmp_path).close()

    assert cmd_check(_args(position=99, session="sess-a")) == 1  # OOR → non-zero exit
    with Store(tmp_path / "command-center" / "state.db") as store:
        assert all(not s.checked for s in store.list_subgoals("sess-a"))


def test_short_aim_backfills_the_first_revision_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc short-aim`` labels the CURRENT AIM and, when it lost one, revision (1) too.

    Revision (1) is what the `/aim` column renders (``aim_column = "first"``), and its label
    does not come along with the current AIM's — so the generator writes both.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cfg = _no_score_cfg()
    cfg.short_aim = True  # type: ignore[attr-defined]
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "command_center.short_aim.generate",
        lambda aim, **kw: f"label:{aim.split(':')[0]}",
    )
    (tmp_path / "command-center").mkdir(parents=True)
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "first aim: ccc ls lists it")
        store.set_aim("s1", "second aim: pytest -q green")  # revision (1) carries no label

    assert cli.cmd_short_aim(argparse.Namespace(session="s1", dry_run=None)) == 0

    with Store(db) as store:
        session = store.get("s1")
    assert session is not None
    assert session.short_aim == "label:second aim"
    assert session.first_short_aim == "label:first aim"

    # Idempotent: an already-labelled revision (1) is not regenerated (no second codex call).
    monkeypatch.setattr("command_center.short_aim.generate", lambda aim, **kw: "regenerated")
    assert cli.cmd_short_aim(argparse.Namespace(session="s1", dry_run=None)) == 0
    with Store(db) as store:
        session = store.get("s1")
    assert session is not None and session.first_short_aim == "label:first aim"


def test_set_aim_first_rewrites_revision_one_without_adding_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ccc set-aim --first`` adapts ``/aim (1)`` in place; the current AIM stays put."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cfg = _no_score_cfg()
    # The label regenerates: it is what the narrow /aim column shows.
    setattr(cfg, "short_aim", True)  # noqa: B010 — _no_score_cfg is an untyped stub object
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    spawned: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", lambda argv, **kw: spawned.append(argv))
    (tmp_path / "command-center").mkdir(parents=True)
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "vague first aim")
        store.set_aim("s1", "second aim: pytest -q green")
        store.set_short_aim("s1", "vague first aim")  # stale label built on the OLD original

    args = argparse.Namespace(text="first aim, restated: ccc ls lists it", session="s1", first=True)
    assert cli.cmd_set_aim(args) == 0
    assert "first aim rewritten" in capsys.readouterr().out

    with Store(tmp_path / "command-center" / "state.db") as store:
        assert [h.aim for h in store.list_aim_history("s1")] == [
            "first aim, restated: ccc ls lists it",
            "second aim: pytest -q green",
        ]
        session = store.get("s1")
    assert session is not None and session.aim == "second aim: pytest -q green"
    # The stale short label (built on the OLD original) is dropped and regenerated — without
    # this the narrow /aim column keeps showing the pre-edit wording. No re-score: the rewrite
    # did not touch the current AIM.
    assert session.short_aim is None
    assert spawned == [["short-aim", "--session", "s1"]]

    # Re-running is a no-op; an empty --first is refused (exit 1), history untouched.
    assert cli.cmd_set_aim(args) == 0
    assert "first aim unchanged" in capsys.readouterr().out
    blank = argparse.Namespace(text="  ", session="s1", first=True)
    assert cli.cmd_set_aim(blank) == 1
    with Store(tmp_path / "command-center" / "state.db") as store:
        assert store.list_aim_history("s1")[0].aim == "first aim, restated: ccc ls lists it"


def _b5_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("AI_AUTOMATED", raising=False)  # set-aim's default stamp reads it
    cfg = _no_score_cfg()
    setattr(cfg, "short_aim", False)  # noqa: B010 — no detached label generator in the test
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    (tmp_path / "command-center").mkdir(parents=True)
    return tmp_path / "command-center" / "state.db"


def test_b5_set_aim_by_defaults_to_user_and_accepts_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc set-aim`` stamps ``user`` by default, ``-b/--by tool`` stamps ``tool``."""
    db = _b5_home(tmp_path, monkeypatch)
    assert cli.main(["set-aim", "the user's aim", "--session", "s1"]) == 0
    assert cli.main(["set-aim", "relay audit note", "--session", "s1", "-b", "tool"]) == 0
    assert cli.main(["set-aim", "the user again", "--session", "s1", "--by", "user"]) == 0
    with Store(db) as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history("s1")] == [
            ("the user's aim", "user"),
            ("relay audit note", "tool"),
            ("the user again", "user"),
        ]
    with pytest.raises(SystemExit):  # `launch` is the hook's own stamp, not a CLI choice
        cli.main(["set-aim", "x", "--session", "s1", "--by", "launch"])


def test_tp1991_set_aim_under_ai_automated_defaults_to_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``AI_AUTOMATED`` and without ``--by`` the row is ``tool``; ``--by user`` wins."""
    db = _b5_home(tmp_path, monkeypatch)
    monkeypatch.setenv("AI_AUTOMATED", "1")
    assert cli.main(["set-aim", "an agent's aim", "--session", "s1"]) == 0
    assert cli.main(["set-aim", "told it is mine", "--session", "s1", "--by", "user"]) == 0
    with Store(db) as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history("s1")] == [
            ("an agent's aim", "tool"),
            ("told it is mine", "user"),
        ]


def test_b5_set_aim_first_passes_by_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``ccc set-aim --first`` stamps the row it rewrites with ``--by`` (default ``user``)."""
    db = _b5_home(tmp_path, monkeypatch)
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "launched aim", set_by=None)  # unstamped
        store.set_aim("s1", "second aim", set_by=None)
    assert cli.main(["set-aim", "restated", "--session", "s1", "--first"]) == 0
    with Store(db) as store:
        assert store.list_aim_history("s1")[0].set_by == "user"
    assert cli.main(["set-aim", "by a tool", "--session", "s1", "-f", "-b", "tool"]) == 0
    with Store(db) as store:
        history = store.list_aim_history("s1")
    assert [(r.aim, r.set_by) for r in history] == [("by a tool", "tool"), ("second aim", None)]


def test_b5_aim_history_prints_set_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ccc aim-history`` shows each revision's ``set_by``; a legacy row shows ``-``."""
    db = _b5_home(tmp_path, monkeypatch)
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "legacy aim", set_by=None)
        store.set_aim("s1", "user aim", set_by=models.AIM_SET_BY_USER)
        store.set_aim("s1", "tool aim", set_by=models.AIM_SET_BY_TOOL)
    capsys.readouterr()
    assert cli.main(["aim-history", "--session", "s1"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  ")]
    assert "·  -       legacy aim" in lines[0]
    assert "·  user    user aim" in lines[1]
    assert "·  tool    tool aim  ← current" in lines[2]


def test_tp2020_aim_history_resolves_a_sid_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``aim-history -s <prefix>`` shows the full sid's history; unknown/ambiguous exit 1."""
    db = _b5_home(tmp_path, monkeypatch)
    full = "abcd1234-0000-4000-8000-000000000001"
    with Store(db) as store:
        for sid in (
            full,
            "ffee0001-0000-4000-8000-000000000002",
            "ffee0002-0000-4000-8000-0000003",
        ):
            store.ensure(sid, cwd="/repo")
        store.set_aim(full, "the real aim", set_by=models.AIM_SET_BY_USER)
    capsys.readouterr()
    assert cli.main(["aim-history", "-s", full]) == 0
    expected = capsys.readouterr().out
    assert "the real aim" in expected
    assert cli.main(["aim-history", "-s", "abcd1234"]) == 0
    assert capsys.readouterr().out == expected
    assert cli.main(["aim-history", "-s", "abcd1234", "-j"]) == 0
    assert "the real aim" in capsys.readouterr().out
    assert cli.main(["aim-history", "-s", "deadbeef"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "no such session deadbeef" in captured.err
    assert cli.main(["aim-history", "-s", "ffee"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "ambiguous session id ffee" in captured.err


def _sg_args(items: list[str], **kw: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "session": "s1",
        "items": items,
        "list": False,
        "adaptive": False,
        "merge": False,
        "source": "user",
    }
    base.update(kw)
    return argparse.Namespace(**base)


def test_subgoals_adaptive_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    db = tmp_path / "command-center" / "state.db"

    assert cmd_subgoals(_sg_args(["alpha", "beta"], adaptive=True)) == 0
    with Store(db) as store:
        session = store.get("s1")
        assert session is not None and session.subgoals_adaptive is True  # --adaptive recorded
        beta = next(s for s in store.list_subgoals("s1") if s.text == "beta")
        store.set_subgoal_checked(beta.id, True)

    # --merge regeneration keeps beta's tick (unchanged wording), gamma is new.
    assert cmd_subgoals(_sg_args(["alpha", "beta", "gamma"], adaptive=True, merge=True)) == 0
    with Store(db) as store:
        got = {s.text: s.checked for s in store.list_subgoals("s1")}
    assert got == {"alpha": False, "beta": True, "gamma": False}


def test_check_drift_records_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import drift as drift_mod
    from command_center.cli import cmd_check_drift
    from command_center.models import drift_unresolved

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    # drift_check now defaults OFF (fresh-install INERT contract); this test exercises the
    # drift-recording feature, so opt in explicitly via the on-disk config.
    (tmp_path / "command-center" / "config.toml").write_text(
        "drift_check = true\n", encoding="utf-8"
    )
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("s1")
        store.set_aim("s1", "aim one concrete: pytest -q green")
        store.set_subgoals("s1", ["a", "b"], source="agent")  # history v1 (first, no drift)
        store.set_aim("s1", "aim two concrete: deploy smoke passes")  # AIM rev 2
        store.set_subgoals("s1", ["a", "c"], source="agent", merge=True)  # history v2 -> pending

    # Stub the impartial checker (no real LLM) — it flags medium drift.
    monkeypatch.setattr(
        drift_mod,
        "check_drift",
        lambda facts, model, **_k: {
            "severity": "medium",
            "drift": True,
            "reason": "dropped sub-goal b",
            "dimensions": {},
            "dropped": ["b"],
            "weakened": [],
        },
    )
    assert cmd_check_drift(argparse.Namespace(session="s1")) == 0
    with Store(db) as store:
        session = store.get("s1")
        assert session is not None and session.drift_severity == "medium"
        assert drift_unresolved(session) is True  # blue dot would show
        assert store.list_subgoal_history("s1")[-1].drift_severity == "medium"  # verdict on history


def test_subgoal_history_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_subgoal_history

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("s1")
        store.set_aim("s1", "aim one concrete: pytest -q green")
        store.set_subgoals("s1", ["a", "b"], source="agent")
        store.set_aim("s1", "aim two concrete: deploy smoke passes")
        store.set_subgoals("s1", ["a", "c"], source="agent", merge=True)
        history_id = store.latest_subgoal_history_id("s1")
        assert history_id is not None
        store.set_subgoal_history_drift(history_id, "medium", "dropped sub-goal b", "{}")
    capsys.readouterr()  # drain
    assert cmd_subgoal_history(argparse.Namespace(session="s1")) == 0
    out = capsys.readouterr().out
    assert "Sub-goal history" in out
    assert "drift:medium" in out and "from AIM v" in out


def test_uncheck_clears_the_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    _seed_two_sessions(tmp_path).close()

    assert cmd_check(_args(position=2, session="sess-a")) == 0
    assert cmd_check(_args(position=2, session="sess-a", uncheck=True)) == 0
    with Store(tmp_path / "command-center" / "state.db") as store:
        assert all(not s.checked for s in store.list_subgoals("sess-a"))


def _stub_open_tab(
    monkeypatch: pytest.MonkeyPatch, launcher: str = "iterm_applescript"
) -> list[str]:
    """Record every ``terminal.start_job_launch`` call; *launcher* is the rung it reports.

    ``open-job`` uses the rung-returning twin of ``start_job_in_new_tab`` (tp#90) so it can
    say WHERE the job landed; ``""`` means nothing launched.
    """
    calls: list[str] = []

    def _fake(session_id: str, force: bool = False, auto: bool = False) -> str:
        del force, auto
        calls.append(session_id)
        return launcher

    monkeypatch.setattr("command_center.terminal.start_job_launch", _fake)
    return calls


def test_open_job_opens_a_tab_for_a_valid_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-open", "/Users/x/repo", "Migrate tickets")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="job-open")) == 0
    assert calls == ["job-open"]  # routed through the SAME helper the TUI's r uses
    assert "opening future job" in capsys.readouterr().out


def test_open_job_rejects_unknown_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="nope")) == 1
    assert not calls  # never opened a tab
    assert "no such job" in capsys.readouterr().err


def test_open_job_rejects_non_draft_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("live-sess", cwd="/Users/x/repo")  # a normal (non-draft) session
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="live-sess")) == 1
    assert not calls
    assert "not a future job" in capsys.readouterr().err


def test_open_job_rejects_archived_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-archived", "/Users/x/repo", "Old idea")
    store.update_fields("job-archived", archived=True)
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="job-archived")) == 1
    assert not calls
    assert "archived" in capsys.readouterr().err


def _write_job_file(tmp_path: Path, session_id: str, aim: str = "Do the thing") -> Path:
    """A real future-job markdown file (as the in-note button passes to --file)."""
    from command_center import future_files

    path = tmp_path / f"{future_files.display_hash(session_id)}-job.md"
    path.write_text(
        future_files.serialize(session_id=session_id, aim=aim, repo="home/ccc"),
        encoding="utf-8",
    )
    return path


def test_open_job_from_file_reads_session_id_and_opens_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    sid = "8442ec48-2890-4b41-8315-0f12df96077c"
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(sid, "/Users/x/repo", "Migrate tickets")
    store.close()
    calls = _stub_open_tab(monkeypatch)
    job_file = _write_job_file(tmp_path, sid)

    assert cmd_open_job(argparse.Namespace(session_id=None, file=str(job_file))) == 0
    assert calls == [sid]  # session_id came from the file's frontmatter
    assert "opening future job" in capsys.readouterr().out


def test_open_job_rejects_both_id_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)
    job_file = _write_job_file(tmp_path, "8442ec48-2890-4b41-8315-0f12df96077c")

    assert cmd_open_job(argparse.Namespace(session_id="8442", file=str(job_file))) == 1
    assert not calls
    assert "not both" in capsys.readouterr().err


def test_open_job_rejects_neither_id_nor_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id=None, file=None)) == 1
    assert not calls
    assert "session_id or --file" in capsys.readouterr().err


def test_open_job_file_without_session_id_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)
    bad = tmp_path / "no-frontmatter.md"
    bad.write_text("just some text, no session_id", encoding="utf-8")

    assert cmd_open_job(argparse.Namespace(session_id=None, file=str(bad))) == 1
    assert not calls
    assert "no session_id" in capsys.readouterr().err


def test_open_job_file_missing_path_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    missing = str(tmp_path / "does-not-exist.md")
    assert cmd_open_job(argparse.Namespace(session_id=None, file=missing)) == 1
    assert not calls
    assert "cannot read" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# unique-prefix job-id resolution (`ccc start-job ad2096c4` where ad2096c4 is the
# 8-char id shown by `ccc jobs`) — routed through the shared store.resolve_job_id.
# --------------------------------------------------------------------------- #
_UUID_A = "ad2096c4-0000-4000-8000-000000000001"
_UUID_B = "ad2096c4-0000-4000-8000-000000000002"  # shares the 8-char display prefix with A
_UUID_C = "be317d55-0000-4000-8000-000000000003"


def test_open_job_resolves_a_unique_id_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_C, "/Users/x/repo", "Only one with this prefix")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # `be317d55` is a unique prefix → resolves to the full UUID and opens its tab.
    assert cmd_open_job(argparse.Namespace(session_id="be317d55")) == 0
    assert calls == [_UUID_C]  # the tab opened for the full id, not the prefix
    assert "opening future job" in capsys.readouterr().out


def test_open_job_exact_full_id_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.create_draft(_UUID_B, "/Users/x/repo", "Job B")  # shares A's 8-char prefix
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # An exact full id wins outright even though B shares its 8-char display prefix.
    assert cmd_open_job(argparse.Namespace(session_id=_UUID_A)) == 0
    assert calls == [_UUID_A]
    assert "opening future job" in capsys.readouterr().out


def test_open_job_ambiguous_prefix_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.create_draft(_UUID_B, "/Users/x/repo", "Job B")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # `ad2096` is a prefix of BOTH A and B → ambiguous, no tab opened.
    assert cmd_open_job(argparse.Namespace(session_id="ad2096")) == 1
    assert not calls
    assert "ambiguous job id ad2096" in capsys.readouterr().err


def test_open_job_unknown_prefix_reports_no_such_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="ffffffff")) == 1
    assert not calls
    assert "no such job" in capsys.readouterr().err


def test_start_job_resolves_a_unique_id_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported bug: `ccc start-job <8-char>` must launch, not error 'no such job'."""
    from command_center.cli import cmd_start_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress any detached ccc spawn
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_C, "/no/such/dir", "Do the thing", prompt="run it")
    store.close()

    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(session_id="be317d55"))
    # The full UUID (not the prefix) reaches the `claude --session-id` argv.
    assert _UUID_C in captured["argv"]
    assert "be317d55" not in captured["argv"]


def _make_scheduled_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_date: str) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress any detached ccc spawn
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        "job-sched", "/no/such/dir", "Re-enable FileVault", prompt="run it", start_date=start_date
    )
    store.close()


def test_start_job_refuses_before_start_date_non_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr(
        "command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: False})()
    )
    called: list[str] = []
    monkeypatch.setattr("command_center.cli.os.execvp", lambda *_a: called.append("exec"))

    assert cmd_start_job(argparse.Namespace(session_id="job-sched")) == 1
    assert not called  # never launched
    store = Store(tmp_path / "command-center" / "state.db")
    assert store.get("job-sched").draft is True  # type: ignore[union-attr]  # untouched
    store.close()


def test_start_job_force_overrides_start_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(session_id="job-sched", force=True))
    assert captured["stdin"] == ["run it"] and "run it" not in captured["argv"]


def test_start_job_tty_yes_launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr("command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: True})())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(session_id="job-sched"))
    assert captured["stdin"] == ["run it"] and "run it" not in captured["argv"]


def test_start_job_tty_no_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date, timedelta

    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, (date.today() + timedelta(days=30)).isoformat())
    monkeypatch.setattr("command_center.cli.sys.stdin", type("S", (), {"isatty": lambda s: True})())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")  # Enter = No
    monkeypatch.setattr(
        "command_center.cli.os.execvp", lambda *_a: (_ for _ in ()).throw(_StopExec)
    )

    assert cmd_start_job(argparse.Namespace(session_id="job-sched")) == 1
    store = Store(tmp_path / "command-center" / "state.db")
    assert store.get("job-sched").draft is True  # type: ignore[union-attr]
    store.close()


def test_start_job_past_start_date_needs_no_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.cli import cmd_start_job

    _make_scheduled_draft(tmp_path, monkeypatch, "2020-01-01")  # date already reached
    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(session_id="job-sched"))
    assert captured["stdin"] == ["run it"] and "run it" not in captured["argv"]


# ---- done-job / delete-job / restore-job ------------------------------------
def _seed_filed_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str) -> Path:
    """A draft whose future file exists in the tmp-vault future root; returns the file."""
    from command_center import config as _config
    from command_center import future_files

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress detached ccc spawns
    cfg = _config.load_config()  # conftest points every vault dir at tmp_path
    cfg.future_files = True  # these tests exercise the job-file lifecycle (tp#2266 gate)
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(exist_ok=True)
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.create_draft(sid, str(repo_dir), "Ship the feature", prompt="run it")
        file = (
            Path(cfg.future_dir).expanduser()
            / "other"
            / "repo"
            / future_files.job_filename(sid, "Ship the feature")
        )
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(
            future_files.serialize(
                session_id=sid,
                aim="Ship the feature",
                status="registered",
                repo=str(repo_dir),
                prompt="run it",
                created="2026-07-01",
            ),
            encoding="utf-8",
        )
        rel = str(file.relative_to(Path(cfg.vault_root).expanduser()))
        store.update_fields(sid, future_file=rel)
    return file


_JOB_UUID = "aaaa1111-2222-4333-8444-555566667777"


def test_done_job_promotes_draft_to_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center.cli import cmd_done_job

    file = _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_done_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "marked done" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is False and row.done is True and row.done_at > 0
        assert row.archived is False  # a DONE session, not a cancelled draft
    # The future file left the live scan with a terminal "done" status.
    assert not file.exists()
    archive = Path(_config.load_config().future_dir).expanduser() / "_archive"
    copies = list(archive.glob("*.md"))
    assert len(copies) == 1
    assert 'status: "done"' in copies[0].read_text(encoding="utf-8")


def test_done_job_rejects_non_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_done_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.ensure("live-sess", cwd="/repo")
    assert cmd_done_job(argparse.Namespace(session_id="live-sess", file=None)) == 1
    assert "not a live future job" in capsys.readouterr().err


def test_delete_job_moves_file_to_trash_and_soft_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center import future_files
    from command_center.cli import cmd_delete_job

    file = _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "deleted future job" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is True
        assert (row.future_file or "").startswith("01-llm/ccc-tasks/delete/")
    assert not file.exists()
    trash = list(Path(_config.load_config().delete_dir).expanduser().rglob("*.md"))
    assert len(trash) == 1
    text = trash[0].read_text(encoding="utf-8")
    assert 'status: "deleted"' in text
    assert 'deleted: "' in text
    # Restore button only — the start/done/delete action row is gone.
    assert future_files._RESTORE_JOB_COMMAND_ID in text
    assert future_files._START_JOB_COMMAND_ID not in text


def test_restore_job_stages_deleted_job_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center import future_files
    from command_center.cli import cmd_delete_job, cmd_restore_job

    _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert cmd_restore_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    assert "staged back into FUTURE" in capsys.readouterr().out
    cfg = _config.load_config()
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is False
    assert not list(Path(cfg.delete_dir).expanduser().rglob("*.md"))  # trash emptied
    live = list(Path(cfg.future_dir).expanduser().rglob("*.md"))
    assert len(live) == 1
    text = live[0].read_text(encoding="utf-8")
    assert 'status: "registered"' in text
    assert "`BUTTON[start-job, done-job, delete-job]`" in text
    assert future_files._RESTORE_JOB_COMMAND_ID not in text


def _withdrawn_relay_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str) -> None:
    """A relay successor draft its launcher withdrew, its transfer then FAILED (tp#2449 D2)."""
    from command_center.transfer_store import FAILED, Transfer, new_transfer_id

    _seed_filed_draft(tmp_path, monkeypatch, sid)
    with Store(tmp_path / "command-center" / "state.db") as store:
        transfer = Transfer(
            transfer_id=new_transfer_id(),
            source_session="relay-src",
            target_session=sid,
            target_label="private",
            cwd=str(tmp_path / "repo"),
            source_aim="tp#1 done",
            prompt_sha256="ab" * 32,
        )
        store.create_transfer(transfer, 1_800_000_000_000)
        assert store.withdraw_draft(sid) is True
        store.transition_transfer(
            transfer.transfer_id, FAILED, 1_800_000_000_001, failure="launch: no terminal tab"
        )


def test_restore_job_refuses_a_withdrawn_relay_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: restore-job must not revive a draft its relay withdrew."""
    from command_center.cli import cmd_restore_job

    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_restore_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 1
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_mark_done_undo_leaves_a_withdrawn_relay_draft_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: `mark-done --undo` must not un-archive a draft its relay withdrew."""
    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cli.main(["mark-done", "--session", _JOB_UUID, "--undo"]) == 0
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_archive_undo_refuses_a_withdrawn_relay_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2449 O7: `archive -u` must not un-archive a draft its relay withdrew either."""
    from command_center.cli import cmd_archive

    _withdrawn_relay_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_archive(argparse.Namespace(session_id=_JOB_UUID, undo=True)) == 1
    assert "withdrawn relay successor draft" in capsys.readouterr().err
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None and row.draft and row.archived
        assert store.claim_draft(_JOB_UUID) is False


def test_restore_job_reregisters_pruned_row_from_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config as _config
    from command_center.cli import cmd_delete_job, cmd_restore_job

    _seed_filed_draft(tmp_path, monkeypatch, _JOB_UUID)
    assert cmd_delete_job(argparse.Namespace(session_id=_JOB_UUID, file=None)) == 0
    cfg = _config.load_config()
    trash = list(Path(cfg.delete_dir).expanduser().rglob("*.md"))[0]
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.delete(_JOB_UUID)  # the row is gone — only the trashed file remains
    assert cmd_restore_job(argparse.Namespace(session_id=None, file=str(trash))) == 0
    assert "re-registered" in capsys.readouterr().out
    with Store(tmp_path / "command-center" / "state.db") as store:
        row = store.get(_JOB_UUID)
        assert row is not None
        assert row.draft is True and row.archived is False
        assert row.aim == "Ship the feature"
    assert not trash.exists()
    assert len(list(Path(cfg.future_dir).expanduser().rglob("*.md"))) == 1


# --- multi-account: statusline usage capture routing ----------------------------


def test_account_from_env_matches_configured_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLAUDE_CONFIG_DIR pointing at a configured account resolves to that label."""
    from command_center import config

    work = (tmp_path / "work").resolve()
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": work},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    assert cli._account_from_env() == "work"


def test_account_from_env_unconfigured_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An env dir matching no configured account → None (caller must skip the write)."""
    from command_center import config

    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "somewhere-else"))
    assert cli._account_from_env() is None


def test_account_from_env_single_account_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No env var + exactly one configured account → that sole label."""
    from command_center import config

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": tmp_path / "priv"})
    assert cli._account_from_env() == "private"


def test_account_from_env_multi_without_env_is_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No env var + several accounts → the FIRST (default) label.

    By accounts.py's invariant the default account runs with CLAUDE_CONFIG_DIR UNSET, so
    an unset env unambiguously IS the default account (no guessing). This is the bug fix:
    before it, a private session under a two-account setup never wrote its usage snapshot.
    """
    from command_center import config

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    assert cli._account_from_env() == "private"


def test_account_from_env_set_unknown_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SET env var matching no configured account still returns None (never guess)."""
    from command_center import config

    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "unknown"))
    assert cli._account_from_env() is None


def _live_rate_limits() -> dict:
    import time

    return {
        "five_hour": {"used_percentage": 27, "resets_at": int(time.time()) + 3600},
        "seven_day": {"used_percentage": 93, "resets_at": int(time.time()) + 7 * 86400},
    }


def test_capture_usage_routes_write_to_env_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The captured snapshot lands on the env-selected account, not the private card."""
    import io
    import json

    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = (tmp_path / "work").resolve()
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": work},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    payload = json.dumps({"session_id": "s1", "rate_limits": _live_rate_limits()})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    data = cli._read_statusline_stdin()
    assert data is not None
    cli._capture_usage_from_payload(data)
    assert usage.read_usage() is None  # NOT the private card
    assert usage.read_usage("work") is not None  # landed on the work account


def test_capture_usage_skips_write_when_account_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unresolvable account skips the write entirely — no card is contaminated."""
    import io
    import json

    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(
        config,
        "claude_config_dirs",
        lambda: {"private": tmp_path / "priv", "work": tmp_path / "work"},
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "unconfigured"))
    payload = json.dumps({"session_id": "s1", "rate_limits": _live_rate_limits()})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    data = cli._read_statusline_stdin()
    assert data is not None
    cli._capture_usage_from_payload(data)
    assert usage.read_usage() is None
    assert usage.read_usage("work") is None
    # Nothing was written at all.
    assert not list(config.app_home().glob("usage*.json"))


# ---- restart-tui ------------------------------------------------------------
def test_restart_tui_with_no_running_tui_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import jumpstate
    from command_center.cli import cmd_restart_tui

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    assert jumpstate.get_tui() is None  # no TUI registered

    requested: list[bool] = []
    monkeypatch.setattr(jumpstate, "request_restart", lambda: requested.append(True))

    assert cmd_restart_tui(argparse.Namespace()) == 1
    assert not requested  # never even asked for a restart
    assert "no running ccc TUI" in capsys.readouterr().err


def test_restart_tui_exit_code_unchanged_with_stale_panel_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#70 D8: a stale panel server only adds a hint; the TUI contract (exit 0) holds."""
    import os

    from command_center import jumpstate
    from command_center import panelserver as ps

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CCC_HOME", raising=False)
    (tmp_path / "command-center").mkdir(parents=True)
    ps.write_pidfile(ps.paths(), os.getpid(), "ready", 0)  # alive, stale stamp
    tuis = iter([(111, "w0t0p0:A"), None, (111, "w0t0p0:A")])
    monkeypatch.setattr(jumpstate, "get_tui", lambda: next(tuis, (111, "w0t0p0:A")))
    monkeypatch.setattr(jumpstate, "request_restart", lambda: None)
    monkeypatch.setattr(jumpstate, "peek_restart", lambda: False)
    monkeypatch.setattr(cli, "_RESTART_POLL_SEC", 0.0)

    assert cli.cmd_restart_tui(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "restarted ccc TUI" in out
    assert "panel server is stale — ccc panel-server --restart" in out


# ---- mark-done --close / --quiet -------------------------------------------
def test_mark_done_close_arms_close_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mark-done --close` stamps close_requested_at (> 0) alongside marking done."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    assert cli.main(["mark-done", "--session", "s1", "--close"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is True and got.close_requested_at > 0


def test_mark_done_close_is_noop_under_ccc_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under a headless/SDK entrypoint (CCC_INTERNAL) arming is skipped but mark-done still wins."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    assert cli.main(["mark-done", "--session", "s1", "--close"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is True
    assert got.close_requested_at == 0  # arming no-op'd
    assert "--close ignored" in capsys.readouterr().err


def test_mark_done_undo_clears_armed_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`mark-done --undo` disarms any pending close so a resumed session won't self-close."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", close_requested_at=1_234_567)  # previously armed
    assert cli.main(["mark-done", "--session", "s1", "--undo"]) == 0
    with Store() as store:
        got = store.get("s1")
    assert got is not None and got.done is False and got.close_requested_at == 0


def test_mark_done_close_and_undo_is_argparse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--close` and `--undo` are mutually exclusive — argparse rejects them together."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with pytest.raises(SystemExit):
        cli.main(["mark-done", "--session", "s1", "--close", "--undo"])


def test_mark_done_quiet_produces_no_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`-q` suppresses the human summary — stdout stays empty on success."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert cli.main(["mark-done", "--session", "s1", "-q"]) == 0
    assert capsys.readouterr().out == ""


# ---- close-now -------------------------------------------------------------
_CLOSE_PID = 4321
_CLOSE_START = "Tue Sep  2 23:00:00 2026"


def _no_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_CLOSE_NOW_SETTLE_SEC", 0.0)  # don't actually sleep
    monkeypatch.setattr(cli, "_CLOSE_NOW_RENDER_SEC", 0.0)


def _barrier(enabled: bool) -> None:
    """Write the Stop-barrier switch (and a fast lease window) into this test's config."""
    from command_center import config

    cfg = config.load_config()
    cfg.stop_barrier_enabled = enabled
    cfg.stop_barrier_wait_sec = 1
    cfg.stop_barrier_settle_sec = 0
    config.save_config(cfg)


def _quiet_tree() -> dict[int, object]:
    """The bound claude plus a long-lived non-hook child (an MCP server) — a drained chain."""
    from command_center.snapshot import PsRow

    return {
        _CLOSE_PID: PsRow(1, "ttys009", "S+", "claude"),
        5000: PsRow(_CLOSE_PID, "ttys009", "S", "node /opt/mcp/server.js"),
    }


def _stub_drain_probes(monkeypatch: pytest.MonkeyPatch, table: dict[int, object]) -> None:
    """Run the REAL waiter against a stubbed ``ps`` — no process, no sleeping."""
    from command_center import terminal

    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(terminal, "ps_table", lambda: table)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: _CLOSE_START)


def _refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the desktop notification a refused close fires."""
    notes: list[str] = []
    monkeypatch.setattr(cli, "_notify_close_now", notes.append)
    return notes


def test_close_now_sigterms_the_bound_pid_once_the_chain_is_drained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proven-drained path: SIGTERM the --pid the hook bound, then close its tab."""
    import signal

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 0
    assert killed == [(_CLOSE_PID, signal.SIGTERM)]
    assert closed == ["w0t1p0:FRESH"]


def test_close_now_refuses_while_stop_hooks_are_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook that outlives the wait leaves the process AND the tab alive (exit 1)."""
    from command_center import terminal

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    monkeypatch.setattr(
        cli,
        "_wait_for_stop_drain",
        lambda *_a, **_k: (terminal.DRAIN_RUNNING, ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]),
    )
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "Stop hooks still running" in notes[0] and "run-stop-hook.sh" in notes[0]
    assert "NOT closed" in (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")


def test_close_now_refuses_when_the_baseline_table_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty ps table is a FAILED observation, never proof of quiet — nothing is killed."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, {})  # snapshot.read_ps returns {} on any failure
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "could not be identified (ps unreadable)" in notes[0]


def test_close_now_refuses_a_pid_recycled_during_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different start time means the number was handed to a newcomer — never signal it."""
    from command_center import terminal

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    starts = iter([_CLOSE_START, "Wed Sep  3 07:00:00 2026"])
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, "later"))
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "no longer this session's claude" in notes[0]


def test_close_now_refuses_when_no_pid_can_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --pid and no live registry entry: there is nothing to bind, so nothing is closed."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    notes = _refusals(monkeypatch)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=0)
    assert cli.cmd_close_now(args) == 1
    assert not closed
    assert notes and "no live Claude pid" in notes[0]


# ---- close-now: restore vs retire of the claimed arm (tp#232) ---------------
_CLOSE_BOUND = f"{_CLOSE_PID}:{_CLOSE_START}"
_CLOSE_OWN = "8800:Tue Sep  2 23:05:00 2026"  # the close-now process's own "pid:start"


def _claimed_arm(bound: str = "") -> CloseClaim:
    """Arm + claim a close for s1 as the Stop hook would; *bound* fakes a restored arm."""
    from command_center.models import now_ms

    with Store() as store:
        store.ensure("s1", cwd="/repo")
        armed_at = now_ms()
        token = store.arm_close("s1", armed_at)
        if bound:
            store.claim_after_turn("s1", armed_at, 600_000)
            assert store.restore_close(
                "s1", armed_at=armed_at, token=token, bound=bound, now=armed_at, ttl_ms=600_000
            )
        kind, claim = store.claim_after_turn("s1", armed_at, 600_000)
    assert kind == "close" and isinstance(claim, CloseClaim)
    return claim


def _close_args(claim: CloseClaim | None, pid: int = _CLOSE_PID) -> argparse.Namespace:
    if claim is None:  # legacy argv: no arm identity at all
        return argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=pid)
    return argparse.Namespace(
        session="s1",
        iterm="w0t1p0:FRESH",
        pid=pid,
        armed_at=claim.armed_at,
        token=claim.token,
        bound=claim.bound,
    )


def _no_tab_effects(monkeypatch: pytest.MonkeyPatch) -> tuple[list[object], list[str]]:
    killed: list[object] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    return killed, closed


def _stub_wait(monkeypatch: pytest.MonkeyPatch, state: str, cause: str = "") -> None:
    """Replace the drain waiter: return *state*, typing an unknown one as *cause*."""

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        if cause and unknown_causes is not None:
            unknown_causes.append(cause)
        running = ["/bin/zsh /home/me/.claude/run-stop-hook.sh"] if state == "running" else []
        return state, running

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)


def _arm_row() -> tuple[int, str, str]:
    with Store() as store:
        row = store.get("s1")
    assert row is not None
    return row.close_requested_at, row.close_token, row.close_bound


def _setup_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    # close-now's own identity (its token holder) stays out of the stubbed ps sequence.
    monkeypatch.setattr(cli, "_own_identity", lambda: (_CLOSE_OWN, False))
    return _refusals(monkeypatch)


@pytest.mark.parametrize(
    ("state", "cause"),
    [("running", ""), ("unknown", cli.CLOSE_PS_UNREADABLE)],
    ids=["hooks_running", "ps_unreadable"],
)
def test_close_now_transient_refusal_restores_the_arm_bound_to_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, cause: str
) -> None:
    """HOOKS_RUNNING / PS_UNREADABLE hand the arm back, original stamp, bound to pid:start."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, state, cause)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert notes and "re-armed until" in notes[0] and "NEXT turn" in notes[0]
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "NOT closed (re-armed)" in log


def _holder_row() -> tuple[int, str]:
    with Store() as store:
        row = store.get("s1")
    assert row is not None
    return row.close_claimed_at, row.close_holder


def test_close_now_holds_its_token_under_its_own_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1595: the hook claims holderless; close-now registers itself before it waits."""
    _setup_close(tmp_path, monkeypatch)
    seen: list[tuple[int, str]] = []

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        del unknown_causes
        seen.append(_holder_row())
        return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert _holder_row()[1] == ""  # the Stop hook's claim: time only
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert len(seen) == 1
    claimed_at, holder = seen[0]
    assert claimed_at > 0 and holder == _CLOSE_OWN
    # The holder-checked restore succeeded and cleared both columns.
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert _holder_row() == (0, "")


@pytest.mark.parametrize("refused", [True, False], ids=["refusal", "success"])
def test_close_now_never_settles_a_token_another_holder_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """Reclaimed and re-claimed while close-now waited: its restore/retire leave it alone."""
    _setup_close(tmp_path, monkeypatch)
    other = "9999:Tue Sep  2 23:30:00 2026"
    claim = _claimed_arm()

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        del unknown_causes
        with Store() as store:
            claimed_at, holder = _holder_row()
            assert store.reclaim_stale_close(
                "s1", claim.token, holder=holder, claimed_at=claimed_at, now=claim.armed_at + 1
            )
            assert store.claim_close("s1", claim.token, other)
        if refused:
            return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]
        return "drained", []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    _no_tab_effects(monkeypatch)
    assert cli.cmd_close_now(_close_args(claim)) == (1 if refused else 0)
    assert _arm_row() == (0, claim.token, "")
    assert _holder_row()[1] == other


def test_close_now_with_an_unreadable_self_probe_refuses_before_any_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No own identity → refused as ps-unreadable (restored when bound), nothing signalled."""
    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_own_identity", lambda: ("", True))

    def _no_reap(*_a: object) -> tuple[str, str, str, bool]:
        raise AssertionError("the target must not be probed")

    monkeypatch.setattr(cli, "_close_now_reap", _no_reap)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm(bound=_CLOSE_BOUND)
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "own process could not be identified" in log


def test_close_now_without_a_token_registers_no_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy argv (no --token) never holds anything and never probes itself."""
    _setup_close(tmp_path, monkeypatch)

    def _no_probe() -> tuple[str, bool]:
        raise AssertionError("no --token: nothing to hold")

    monkeypatch.setattr(cli, "_own_identity", _no_probe)
    assert cli._close_now_hold("s1", _close_args(None)) == (None, False)


@pytest.mark.parametrize(
    "cause", [cli.CLOSE_PID_GONE, cli.CLOSE_PID_REPLACED], ids=["pid_gone", "pid_replaced"]
)
def test_close_now_permanent_refusal_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """A gone or replaced process retires the arm: nothing to restore, advice to close by hand."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "unknown", cause)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (0, "", "")
    assert notes and "close the tab yourself" in notes[0] and "re-armed until" not in notes[0]


def test_close_now_recycled_pid_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID_REPLACED from the FINAL probe (a different start) retires, never signals."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    starts = iter([_CLOSE_START, "Wed Sep  3 07:00:00 2026"])
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, "later"))
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and _arm_row() == (0, "", "")


def test_close_now_without_a_pid_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NO_PID retires the arm."""
    notes = _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert _arm_row() == (0, "", "")
    assert notes and "no live Claude pid" in notes[0]


def test_close_now_unreadable_baseline_start_never_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty baseline start stamp refuses outright — even a drained chain is not killed."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")
    _stub_wait(monkeypatch, "drained")
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (0, "", "")  # no verified identity and no hook binding → retired


def test_close_now_unreadable_baseline_restores_on_the_hook_verified_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored arm the hook re-verified this Stop keeps its binding across a ps hiccup."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm(bound=_CLOSE_BOUND)
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)


@pytest.mark.parametrize("which", ["table", "start"])
def test_close_now_unreadable_final_probe_refuses_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The post-render probe failing (table or start) is PS_UNREADABLE: no kill, re-armed."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "drained")
    if which == "table":
        tables = iter([_quiet_tree()])
        monkeypatch.setattr(terminal, "ps_table", lambda: next(tables, {}))
    else:
        starts = iter([_CLOSE_START])
        monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, ""))
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)


def test_close_now_legacy_argv_never_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close-now without --token (an old hook) refuses without handing anything back."""
    _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "running")
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(None)) == 1
    assert _arm_row() == (0, claim.token, "")  # in flight, untouched — never restored


def test_close_now_message_follows_the_restore_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost compare-and-swap (the arm was replaced) says 'not re-armed', not 'NEXT turn'."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "running")
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    with Store() as store:
        newer = store.arm_close("s1", claim.armed_at + 1)  # re-armed while close-now waited
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert _arm_row() == (claim.armed_at + 1, newer, "")  # the newer arm is untouched
    assert notes and "close the tab yourself" in notes[0]
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "NOT closed (not re-armed)" in log


def test_close_now_success_retires_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful close spends the arm: nothing is left in flight."""
    _setup_close(tmp_path, monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 0
    assert killed and closed == ["w0t1p0:FRESH"]
    assert _arm_row() == (0, "", "")
    # tp#1785: the close leaves its session-close line.
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert f"s1\tsession-close\tpid={_CLOSE_PID} path=close-now caller=" in log
    assert "signalled=yes" in log


# ---- close-now: a refusal never retires a handoff token (tp#1595 B4) --------
_EXPIRED_MS = 11 * 60 * 1000  # older than the 10-min Stop-chain TTL


def _handoff_lineage(state: str = "finalized", *, capped: bool = False) -> None:
    """s1 handed off to s2 through a transfer driven to *state* (``""`` = no transfer)."""
    from command_center.transfer_store import ACCEPTED, FINALIZED, OPENED, Transfer

    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.ensure("s2", cwd="/repo")
        if state:
            tid = "t1595b4"
            store.create_transfer(
                Transfer(transfer_id=tid, source_session="s1", target_session="s2", capped=capped),
                1,
            )
            assert store.transition_transfer(tid, OPENED, 2)
            assert store.transition_transfer(tid, ACCEPTED, 3)
            if state == FINALIZED:
                assert store.transition_transfer(tid, FINALIZED, 4)
        store.set_handoff_lineage("s1", "s2", 5)


def _expired_claim() -> CloseClaim:
    """A close arm the Stop chain claimed more than the TTL ago (no TTL restore possible)."""
    from command_center.models import now_ms

    old = now_ms() - _EXPIRED_MS
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.arm_close("s1", old)
        kind, claim = store.claim_after_turn("s1", old, 600_000)
    assert kind == "close" and isinstance(claim, CloseClaim)
    return claim


@pytest.mark.parametrize("case", ["hooks_running", "pid_replaced", "pid_gone"])
def test_close_now_refusal_hands_a_handoff_token_back_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Handed off DURING the wait, then TTL-expired HOOKS_RUNNING, PID_REPLACED or PID_GONE
    → pending, never retired."""
    _setup_close(tmp_path, monkeypatch)
    running = case == "hooks_running"

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        _handoff_lineage()
        if running:
            return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]
        if unknown_causes is not None:
            unknown_causes.append(case)
        return "unknown", []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)  # pending, no new stamp
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "handed back pending for the handoff closer" in log


def test_close_now_on_a_handed_off_row_runs_the_handoff_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adopted token goes through the handoff worker: its refusal hands it back pending."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage()
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", lambda _self, _sid="": [])
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, "")  # pending, no new stamp
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "handoff t1595b4: no live source process" in log


@pytest.mark.parametrize(
    ("state", "capped"),
    [("finalized", True), ("accepted", False), ("", False)],
    ids=["capped", "not_finalized", "no_transfer"],
)
def test_close_now_refusal_without_a_licensed_handoff_still_retires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, capped: bool
) -> None:
    """A capped transfer, an unfinalized one or none at all: retired exactly as before."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage(state, capped=capped)
    _stub_wait(monkeypatch, "unknown", cli.CLOSE_PID_GONE)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (0, "", "")


def test_close_now_refusal_never_retires_a_handoff_token_another_holder_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our hold lost (another closer holds it): the refusal neither restores nor retires."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage()
    other = "9999:Tue Sep  2 23:30:00 2026"
    claim = _expired_claim()
    with Store() as store:
        assert store.hold_close("s1", claim.token, other)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    _no_tab_effects(monkeypatch)
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert _arm_row() == (0, claim.token, "")
    assert _holder_row()[1] == other


@pytest.mark.parametrize(
    ("kind", "cause"),
    [
        ("empty", cli.CLOSE_PS_UNREADABLE),
        ("gone", cli.CLOSE_PID_GONE),
        ("node", cli.CLOSE_PID_REPLACED),
    ],
)
def test_wait_for_stop_drain_types_an_unknown_scan(
    monkeypatch: pytest.MonkeyPatch, kind: str, cause: str
) -> None:
    """The waiter reports WHY a scan was unknown, so close-now can restore or retire."""
    from command_center import terminal
    from command_center.snapshot import PsRow

    tables: dict[str, dict[int, object]] = {
        "empty": {},
        "gone": {1: PsRow(0, "", "S", "launchd")},
        "node": {_CLOSE_PID: PsRow(1, "ttys009", "S+", "node server.js")},
    }
    monkeypatch.setattr(terminal, "ps_table", lambda: tables[kind])
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    causes: list[str] = []
    state, _running = cli._wait_for_stop_drain(_CLOSE_PID, "/repo", 0, 0, unknown_causes=causes)
    assert state == terminal.DRAIN_UNKNOWN and causes == [cause]


# Claude Code's hardened git call (sanitized live `ps` rows): the stdin-watcher `/bin/sh`
# wrapper (pid 20835, a child of the bound claude) and its `git fsmonitor--daemon` child.
_GIT_PS = (Path(__file__).parent / "fixtures" / "drain" / "git_fsmonitor.ps").read_text(
    encoding="utf-8"
)
_GIT_ARGVS = [line.split(None, 4)[4] for line in _GIT_PS.splitlines()]


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("/bin/zsh -c 'echo hi' < /dev/null", "zsh"),
        ("/bin/zsh /home/me/.claude/run-stop-hook.sh 2>/dev/null", "run-stop-hook.sh"),
        ("notify >/dev/null 2>&1", "notify"),
        (">/dev/null", ""),
        (_GIT_ARGVS[0], "git"),
        (_GIT_ARGVS[1], "git"),
        ("/bin/zsh /home/me/.claude/hooks/x.sh -c core.hooksPath=/dev/null", "x.sh"),
        ("/opt/bin/notify '/dev/null'", "notify"),
        ("'/dev/null'", ""),
    ],
)
def test_hook_command_name_never_names_a_null_sink(command: str, name: str) -> None:
    """Regression: a refusal named `null` (a `/dev/null` redirect or git `core.hooksPath`)."""
    from command_center import install

    assert install.hook_command_name(command) == name


@pytest.mark.parametrize("mixed", [False, True])
def test_close_now_drains_past_claude_codes_hardened_git_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    """Regression: a `git fsmonitor--daemon` under claude refused every close ("null").

    Its argv disables every git hook by name, so the `hook` over-match counted it. Now the
    real waiter sees two clean scans and closes; a real hook beside it still refuses, named.
    """
    import signal

    from command_center import config, snapshot, terminal
    from command_center.snapshot import PsRow

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    if mixed:  # one RUNNING scan is the answer: do not spin out the whole wait
        cfg = config.load_config()
        cfg.stop_barrier_wait_sec = 0
        config.save_config(cfg)
    _no_settle(monkeypatch)
    table: dict[int, object] = {**_quiet_tree(), **snapshot.parse_ps(_GIT_PS)}
    if mixed:
        table[6001] = PsRow(_CLOSE_PID, "ttys009", "S", "/bin/zsh /home/me/.claude/hooks/x.sh")
    _stub_drain_probes(monkeypatch, table)
    scans: list[int] = []

    def _scan() -> dict[int, object]:
        scans.append(1)
        return table

    monkeypatch.setattr(terminal, "ps_table", _scan)
    notes = _refusals(monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    if not mixed:
        assert cli.cmd_close_now(args) == 0
        assert len(scans) >= 2 and not notes
        assert killed == [(_CLOSE_PID, signal.SIGTERM)] and closed == ["w0t1p0:FRESH"]
        return
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "Stop hooks still running" in notes[0] and "x.sh" in notes[0]
    assert "null" not in notes[0] and "git" not in notes[0]


def test_close_now_sigterms_a_fresh_live_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Barrier OFF (the escape hatch): a fresh, matching, alive Claude PID is SIGTERM'd."""
    import signal

    from command_center.models import LiveSession

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    live = LiveSession(pid=4321, session_id="s1", cwd="/repo", alive=True)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [live])
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr(
        "command_center.terminal.close_iterm_session", lambda _x: (_ for _ in ()).throw(OSError)
    )
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="", pid=0)) == 0
    assert killed == [(4321, signal.SIGTERM)]


def test_close_now_no_pid_no_iterm_leaves_stale_tab_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored stale iterm id + no live PID + no --iterm → never close (stale-evidence guard)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", iterm_session_id="w0t1p0:STALE")
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])  # no live PID
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="", pid=0)) == 0
    assert not closed  # never close on a store-only (stale) id


def test_close_now_iterm_flag_closes_even_without_a_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Barrier OFF: a hook-supplied fresh --iterm id closes the tab even with no live PID."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=0)) == 0
    assert closed == ["w0t1p0:FRESH"]


def test_close_now_tmux_kills_only_the_matched_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching tmux pane → only that pane id is passed to kill-pane (iTerm untouched)."""
    import subprocess

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    # A two-pane window where only %5 hosts this session's claude.
    monkeypatch.setattr(
        "command_center.terminal.tmux_pane_for_session", lambda _sid: ("ccc:3", "%5")
    )
    runs: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(
        "command_center.terminal.close_iterm_session", lambda _x: (_ for _ in ()).throw(OSError)
    )
    # tmux matched first → iTerm must NOT be touched even though --iterm was supplied.
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="w0t1p0:X", pid=0)) == 0
    assert runs == [["tmux", "kill-pane", "-t", "%5"]]


# ---- locks -----------------------------------------------------------------
def test_locks_marks_a_leased_row_as_committing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row under the Stop lease is listed even with no live holder — and says why."""
    from command_center.models import now_ms

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])  # holder gone
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.acquire_file_lock("s1", "/repo/f.py", now_ms(), {"s1"}, 30 * 60 * 1000)
        store.protect_locks("s1", now_ms() + 90_000)
    assert cli.cmd_locks(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "/repo/f.py" in out and "committing — frees in" in out


# ------------------------------ codex-usage ----------------------------------- #
def test_codex_usage_json_dumps_the_cached_snapshots_per_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--json` reads the caches (no network) and keys them by the fixed home labels."""
    import json

    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    default_home = tmp_path / "codex"
    private_home = tmp_path / "codex-private"
    monkeypatch.setattr(
        config, "codex_homes", lambda: {"default": default_home, "private": private_home}
    )

    def _boom(*_a: object, **_k: object) -> object:
        raise AssertionError("--json must never fetch")

    monkeypatch.setattr(usage, "fetch_codex_usage", _boom)
    path = usage._codex_usage_path(default_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "captured_at": 1788095000,
                "fetched_at": 1788095000,
                "home": str(default_home.resolve()),
                "email": "alice.example@example.com",
                "plan_type": "team",
                "five_hour": {"used_percentage": 100.0, "resets_at": 1788095849},
                "seven_day": {"used_percentage": 23.0, "resets_at": 1788643641},
                "blocked_reason": "included usage limit reached (no credit overflow)",
                "blocked_at": 1788095000,
            }
        ),
        encoding="utf-8",
    )

    assert cli.main(["codex-usage", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"default", "private"}
    assert data["default"]["live"] is True
    assert data["default"]["five_hour"] == {"used_percentage": 100.0, "resets_at": 1788095849}
    assert data["default"]["seven_day"]["used_percentage"] == 23.0
    assert data["default"]["email"] == "alice.example@example.com"
    assert data["private"] == {}  # never fetched → nothing cached

    # -a scopes it to one login; an unknown label is reported and still exits 0.
    assert cli.main(["codex-usage", "-a", "default", "-j"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"default"}
    assert cli.main(["codex-usage", "-a", "nope", "-j"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not a configured CODEX_HOME" in captured.err


def test_codex_usage_prints_one_line_per_home_and_never_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One summary line per login; a home whose fetch fails goes to stderr, exit stays 0."""
    from command_center import config, usage

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    default_home = tmp_path / "codex"
    private_home = tmp_path / "codex-private"
    monkeypatch.setattr(
        config, "codex_homes", lambda: {"default": default_home, "private": private_home}
    )

    def _fake_fetch(home: Path, now: int | None = None) -> usage.Usage | None:
        if home == private_home:
            return None  # no ChatGPT auth.json for that login
        return usage.Usage(
            captured_at=now or 0,
            five_hour=usage.Window(100.0, (now or 0) + 660),
            seven_day=usage.Window(23.0, (now or 0) + 6 * 86400),
            blocked_reason="included usage limit reached (no credit overflow)",
            blocked_at=now or 0,
            live=True,
            email="alice.example@example.com",
            plan_type="team",
        )

    monkeypatch.setattr(usage, "fetch_codex_usage", _fake_fetch)
    assert cli.main(["codex-usage"]) == 0
    captured = capsys.readouterr()
    assert "OpenAI Codex alice.example@example.com (team):" in captured.out
    assert "Session 100% resets in 11m" in captured.out
    assert "Week 23% resets in 6d 0h 0m" in captured.out
    assert "BLOCKED — included usage limit reached (no credit overflow)" in captured.out
    assert "OpenAI Codex private: fetch failed" in captured.err


# --------------------------- direct-execution shim ---------------------------- #
def test_every_module_is_runnable_by_path() -> None:
    """`./command_center/<mod>.py` must never die on the relative-import error.

    Regression for the original report: `./command_center/quota.py` gave
    `permission denied`, and a bare `chmod +x` would only have traded it for
    `attempted relative import with no known parent package`.
    """
    import os
    import subprocess

    pkg = Path(__file__).resolve().parent.parent / "command_center"
    library_exit, cli_exit = 2, 0
    checked = 0
    for module in sorted(pkg.glob("*.py")):
        if module.name in {"__init__.py", "__main__.py", "_direct.py"}:
            continue
        assert os.access(module, os.X_OK), f"{module.name} is not executable"
        assert module.read_text(encoding="utf-8").startswith("#!"), f"{module.name}: no shebang"
        checked += 1
    assert checked > 40, "expected the whole package to be covered"

    # One library module and one real CLI, end to end.
    lib = subprocess.run([str(pkg / "colors.py")], capture_output=True, text=True, check=False)
    assert lib.returncode == library_exit
    assert "library module, not a command" in lib.stderr
    assert "attempted relative import" not in lib.stderr

    cli_run = subprocess.run(
        [str(pkg / "quota.py"), "-h"], capture_output=True, text=True, check=False
    )
    assert cli_run.returncode == cli_exit
    assert "usage: ccc quota" in cli_run.stdout


# ---- archive (tp single-listing) ---------------------------------------------


def test_archive_hides_parked_session_but_keeps_it_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc archive` soft-hides a parked non-draft session; the row (cwd, account) stays."""
    from command_center.cli import cmd_archive

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("parked-1", cwd="/repo")
        store.update_fields("parked-1", config_dir="/Users/x/.claude-work")
    assert cmd_archive(argparse.Namespace(session_id="parked-1", undo=False)) == 0
    assert "archived parked-1" in capsys.readouterr().out
    with Store(db) as store:
        row = store.get("parked-1")
        assert row is not None and row.archived is True and row.draft is False
        assert row.cwd == "/repo" and row.config_dir == "/Users/x/.claude-work"
        assert all(s.session_id != "parked-1" for s in store.list_sessions())
    # idempotent
    assert cmd_archive(argparse.Namespace(session_id="parked-1", undo=False)) == 0
    assert "already archived" in capsys.readouterr().out
    # undo
    assert cmd_archive(argparse.Namespace(session_id="parked-1", undo=True)) == 0
    with Store(db) as store:
        row = store.get("parked-1")
        assert row is not None and row.archived is False


def test_archive_refuses_live_and_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_archive
    from command_center.models import LiveSession

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    live = LiveSession(pid=7, session_id="live-1", cwd="/repo", alive=True)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [live])
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("live-1", cwd="/repo")
        store.create_draft("draft-1", "/repo", "Future thing", prompt="do it")
    assert cmd_archive(argparse.Namespace(session_id="live-1", undo=False)) == 1
    assert "is live" in capsys.readouterr().err
    assert cmd_archive(argparse.Namespace(session_id="draft-1", undo=False)) == 1
    assert "delete-job" in capsys.readouterr().err
    assert cmd_archive(argparse.Namespace(session_id="nope", undo=False)) == 1
    with Store(db) as store:
        for sid in ("live-1", "draft-1"):
            row = store.get(sid)
            assert row is not None and row.archived is False


def test_upsert_from_live_unarchives_a_resumed_parked_session(tmp_path: Path) -> None:
    """A tp-archived session that is resumed shows up in ccc again; a trashed draft does not."""
    from command_center.models import LiveSession

    with Store(tmp_path / "state.db") as store:
        store.ensure("s-arch", cwd="/repo")
        store.update_fields("s-arch", archived=True)
        store.create_draft("d-arch", "/repo", "Trashed draft", prompt="x")
        store.update_fields("d-arch", archived=True)
        store.upsert_from_live(LiveSession(pid=1, session_id="s-arch", cwd="/repo", alive=True))
        store.upsert_from_live(LiveSession(pid=2, session_id="d-arch", cwd="/repo", alive=True))
        s_row, d_row = store.get("s-arch"), store.get("d-arch")
        assert s_row is not None and s_row.archived is False
        assert d_row is not None and d_row.archived is True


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
    assert (args.overseer, args.executor) == ("opus-5.5", "opus-5.5")
    with pytest.raises(SystemExit):
        parser.parse_args(["new-job", "--aim", "x", "-O", "fable-5"])
    assert "fable-5" not in models.NEW_JOB_LLM_CHOICES
    assert "opus-5" not in models.NEW_JOB_LLM_CHOICES  # tp#2032: retired like fable-5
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
