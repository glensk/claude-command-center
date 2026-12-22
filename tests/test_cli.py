"""CLI handler tests — sub-goal checking is session-scoped by position, not global DB id.

Regression guard: `ccc check <n>` must tick the *n*-th sub-goal of the resolved
session, never a global DB id that may belong to a different session sharing the
working directory.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from clistub import (
    _args,
    _no_score_cfg,
    _seed_two_sessions,
    _start_job_exec,
)

from command_center import cli
from command_center.cli import cmd_check, cmd_jobs, cmd_new_job, cmd_resume
from command_center.store import Store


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
    return _start_job_exec(monkeypatch, session_id="job-x")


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
    argv, prompt = _start_job_launch(tmp_path, monkeypatch, overseer="opus", executor="sonnet-5")
    assert argv == [
        "claude",
        "--model",
        "opus",
        "--session-id",
        "job-x",
        "--effort",
        "xhigh",
    ]
    assert prompt.startswith("[orchestration] You are the overseer running as opus.")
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
    _argv, prompt = _start_job_launch(tmp_path, monkeypatch, overseer="opus", executor=executor)
    assert prompt.startswith("[orchestration] You are the overseer running as opus.")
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
        tmp_path, monkeypatch, overseer="opus", executor="opus-4.8", job_type="codex"
    )
    # --model still applies (Claude oversees), but a codex job gets no delegation prefix —
    # instead the job_launch_prefix routes it into /codex-implement-task-and-claude-review.
    assert argv[:3] == ["claude", "--model", "opus"]
    assert "--" not in argv and "[orchestration]" not in prompt
    assert prompt.startswith("/codex-implement-task-and-claude-review ")


def test_start_job_legacy_fable_row_maps_once_to_opus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pre-retirement row never puts Fable in argv/delegation and warns only once."""
    argv = _start_job_argv(tmp_path, monkeypatch, overseer="fable-5", executor="fable-5")
    assert argv[:3] == ["claude", "--model", "opus"]
    assert "fable" not in " ".join(argv).lower()
    assert "[orchestration]" not in argv[-1]
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        "notice: job job-x requested retired model fable-5; launching on opus instead"
    ]


@pytest.mark.parametrize("stored", ["opus-5", "opus-5.5"])
def test_start_job_legacy_opus5_row_launches_on_floating_opus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stored: str,
) -> None:
    """tp#2032: a stored opus-5 or old-default opus-5.5 job (or relay successor draft) never
    launches a pinned 5.x id: it runs on the floating ``--model opus``."""
    argv = _start_job_argv(tmp_path, monkeypatch, overseer=stored, executor=stored)
    assert argv[:3] == ["claude", "--model", "opus"]
    assert not any(arg.startswith("claude-opus-5") for arg in argv)
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        f"notice: job job-x requested retired model {stored}; launching on opus instead"
    ]


def test_start_job_raw_retired_id_row_maps_with_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2036: a stored raw claude-opus-5 maps to the floating opus and says so once."""
    argv = _start_job_argv(
        tmp_path, monkeypatch, overseer="claude-opus-5", executor="claude-opus-5"
    )
    assert argv[:3] == ["claude", "--model", "opus"]
    notices = [line for line in capsys.readouterr().err.splitlines() if "retired model" in line]
    assert notices == [
        "notice: job job-x requested retired model claude-opus-5; launching on opus instead"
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
