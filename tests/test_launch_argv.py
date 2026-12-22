"""Every interactive Claude launch goes through ONE builder and carries ``--name`` + the env var.

PLAN_claude-bridge.md §7.1 / spike S-LAUNCH lists the eight ccc-started launch sites L1–L8.
Each test below drives one site with the builder spied on, and asserts that (a) the site
built its command through :func:`launch_argv.claude_argv`, (b) the session's canonical
name arrived as ``--name <name>``, and (c) ``CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`` (and,
in the typed strings, ``CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1``) reaches the launched
process — in ``os.environ`` before an ``execvp``, or as an ``export`` in a typed shell
string.
"""

from __future__ import annotations

import argparse
import os
import shlex
import stat
from pathlib import Path
from typing import Any

import pytest
from profilestub import LABEL

# The fire-await site needs a claimed ``ccc await`` group; reuse that module's fixture.
from test_await_delivery import (  # noqa: F401  # pylint: disable=unused-import  # registers the fixture
    _claimable,
    _register_env,
    env_fixture,
)

from command_center import accounts, cli, launch_argv, session_continue, snapshot, terminal
from command_center.store import Store

NAME = "voice bridge"
FLAG_EXPORTS = (
    "export CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1; export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1; "
)
# The flags every ccc launch carries, whatever the row (accounts.session_env_flags).
ALWAYS_ON = {accounts.TITLE_VAR: "1", accounts.ACCOUNT_DIALOG_VAR: "1"}


@pytest.fixture(name="spy")
def spy_fixture(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Wrap the builder (recording every call) and make every id resolve to :data:`NAME`."""
    calls: list[dict[str, Any]] = []
    real = launch_argv.claude_argv

    def wrapped(**kwargs: Any) -> list[str]:
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(launch_argv, "claude_argv", wrapped)
    monkeypatch.setattr(launch_argv, "lookup_name", lambda sid: NAME if sid else "")
    for var in (*ALWAYS_ON, "CCC_NO_CODEX", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(var, "x")
        monkeypatch.delenv(var)
    return calls


def _has_name(argv: list[str]) -> bool:
    return argv[:3] == ["claude", "--name", NAME]


def _tabs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def fake(command: str, **_: object) -> bool:
        seen.append(command)
        return True

    monkeypatch.setattr(terminal, "_iterm", fake)
    monkeypatch.setattr(terminal, "_launcher_mode", lambda: "iterm")
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda *_a, **_k: False)
    monkeypatch.setattr(terminal, "_tmux_window", lambda *_a, **_k: False)
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    return seen


def _capture_exec(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_exec(_file: str, argv: list[str]) -> None:
        seen["argv"] = list(argv)
        seen["env"] = dict(os.environ)
        info = os.fstat(0)  # start-job's first prompt rides on stdin (tp#1681 L23)
        regular = stat.S_ISREG(info.st_mode) and not info.st_nlink
        seen["stdin"] = os.pread(0, info.st_size, 0).decode("utf-8") if regular else ""
        raise SystemExit(0)

    monkeypatch.setattr(os, "execvp", fake_exec)
    return seen


@pytest.fixture(name="job")
def job_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    repo = tmp_path / "repo"
    repo.mkdir()
    with Store() as store:
        store.create_draft("job1", str(repo), "aim")
        store.update_fields("job1", config_dir="")
    return "job1"


# --------------------------------------------------------------------------- builder
def test_builder_shapes() -> None:
    assert launch_argv.claude_argv(resume="s1", name="a b", prompt="go") == [
        "claude",
        "--name",
        "a b",
        "--resume",
        "s1",
        "--",
        "go",
    ]
    assert launch_argv.claude_argv(session_id="s1", model="m", effort="high", name="") == [
        "claude",
        "--model",
        "m",
        "--session-id",
        "s1",
        "--effort",
        "high",
    ]
    assert launch_argv.claude_argv(continue_last=True, extra=("--x",), name="") == [
        "claude",
        "--continue",
        "--x",
    ]


@pytest.mark.parametrize(
    "model", ["claude-opus-5", "claude-opus-5-5", "claude-opus-5-6", "claude-opus-5-7", "opus"]
)
def test_builder_never_emits_a_superseded_model_id(model: str) -> None:
    """tp#2032: an Opus 5.x id (even an unknown newer one) launches as the floating
    ``--model opus``, on every path; Opus 4.8 stays pinned."""
    argv = launch_argv.claude_argv(session_id="s1", model=model, name="")
    assert argv == ["claude", "--model", "opus", "--session-id", "s1"]
    kept = launch_argv.claude_argv(session_id="s1", model="claude-opus-4-8", name="")
    assert kept[:3] == ["claude", "--model", "claude-opus-4-8"]


def test_builder_looks_the_name_up_from_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    with Store() as store:
        store.ensure("sid1", cwd="/r")
        store.update_fields("sid1", canonical_name="voice bridge")
    assert launch_argv.claude_argv(resume="sid1")[:3] == ["claude", "--name", "voice bridge"]
    assert launch_argv.claude_argv(resume="unknown") == ["claude", "--resume", "unknown"]


def test_command_string_quotes_and_prefixes() -> None:
    argv = launch_argv.claude_argv(resume="sid", name=NAME, prompt="it's")
    line = launch_argv.claude_command(accounts.LaunchTarget(""), argv, cwd="/a b")
    assert line.startswith("unset ") and FLAG_EXPORTS in line
    assert line.endswith("cd '/a b' && claude --name 'voice bridge' --resume sid -- 'it'\"'\"'s'")
    sub = launch_argv.claude_command(accounts.LaunchTarget(""), argv, cwd="/r", subshell=True)
    assert sub.startswith("cd /r && ( unset ") and sub.endswith(" )")
    assert shlex.split(sub.split("( ", 1)[1].rsplit(" )", 1)[0].rsplit("; ", 1)[1])[:3] == [
        "claude",
        "--name",
        NAME,
    ]


def test_env_flags_always_disable_the_terminal_title_and_account_dialog() -> None:
    assert accounts.session_env_flags(accounts.LaunchTarget("")) == ALWAYS_ON
    assert accounts.session_env_flags(accounts.LaunchTarget("", True)) == {
        **ALWAYS_ON,
        "CCC_NO_CODEX": "1",
    }


@pytest.mark.parametrize("profiled", [False, True])
@pytest.mark.parametrize("rendering", ["env", "exec", "pin", "typed"])
def test_every_rendering_carries_the_always_on_flags(
    rendering: str, profiled: bool, exe: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env dict, both exec pins and the typed relaunch line all carry the account-dialog
    switch, a launch-profile row included: a moved session must never park at Claude Code's
    "belongs to another account" dialog on any ccc launch."""
    del exe  # configures the profile the typed line resolves
    label = LABEL if profiled else ""
    target = accounts.LaunchTarget("", False, label)
    for var in ALWAYS_ON:
        monkeypatch.setenv(var, "x")
        monkeypatch.delenv(var)
    monkeypatch.setattr(accounts, "_mem_env", lambda _base: {})
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    monkeypatch.setattr(launch_argv, "lookup_name", lambda _sid: "")
    if rendering == "typed":
        line = accounts.relaunch_command(target, "sid", "/repo")
        assert FLAG_EXPORTS in line
        assert (f"export {accounts.PROFILE_VAR}={label}; " in line) is profiled
        return
    if rendering == "env":
        env = accounts.session_launch_env(target, {})
    else:
        if rendering == "exec":
            accounts.session_apply_to_environ(target)
        else:
            accounts.pin_environ("", False, label)
        env = dict(os.environ)
    assert {name: env.get(name) for name in ALWAYS_ON} == ALWAYS_ON
    assert env.get(accounts.PROFILE_VAR, "") == label


# --------------------------------------------------------------------------- L1–L8
def test_l1_resume_in_new_tab(spy: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _tabs(monkeypatch)
    assert terminal.resume_in_new_tab("/repo", "sid", "")
    assert spy and spy[-1]["resume"] == "sid"
    assert FLAG_EXPORTS in seen[0] and "claude --name 'voice bridge' --resume sid" in seen[0]


def test_l1_resume_in_new_tab_tmux(
    spy: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(terminal, "_launcher_mode", lambda: "tmux")
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)

    def fake_tmux(cmd: str, **_k: object) -> bool:
        seen.append(cmd)
        return True

    monkeypatch.setattr(terminal, "_tmux_window", fake_tmux)
    assert terminal.resume_in_new_tab("/repo", "sid", "")
    assert spy and FLAG_EXPORTS in seen[0] and "--name 'voice bridge'" in seen[0]


def test_l2_cmd_resume(
    spy: list[dict[str, Any]], job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import core

    with Store() as store:
        store.update_fields(job, draft=False)
    monkeypatch.setattr(core, "resume_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    seen = _capture_exec(monkeypatch)
    with pytest.raises(SystemExit):
        cli.cmd_resume(argparse.Namespace(session_id=job))
    assert spy and _has_name(seen["argv"]) and seen["env"][accounts.TITLE_VAR] == "1"


def test_l3_cmd_fire_attached(
    spy: list[dict[str, Any]], job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store() as store:
        store.update_fields(job, draft=False, prompt="go", fire_at=999)
    seen = _capture_exec(monkeypatch)
    with pytest.raises(SystemExit):
        cli.cmd_fire_attached(argparse.Namespace(session_id=job))
    assert spy and _has_name(seen["argv"]) and seen["argv"][-2:] == ["--resume", job]
    assert seen["stdin"] == "go"  # tp#1681 L24: the parked prompt rides on stdin
    assert seen["env"][accounts.TITLE_VAR] == "1"


def test_prompt_argv_fire_attached_keeps_the_prompt_out_of_argv(
    spy: list[dict[str, Any]], job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1681 L24: `ccc fire-attached` resumes with the parked prompt on stdin only."""
    secret = "HANDOVER: parked state for the resumed session"
    with Store() as store:
        store.update_fields(job, draft=False, prompt=secret, fire_at=999)
    seen = _capture_exec(monkeypatch)
    before = os.fstat(0)
    with pytest.raises(SystemExit):
        cli.cmd_fire_attached(argparse.Namespace(session_id=job))
    assert spy and "--" not in seen["argv"]
    assert not any("HANDOVER" in part for part in seen["argv"])
    assert seen["stdin"] == secret
    after = os.fstat(0)
    assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)  # fd 0 restored


@pytest.mark.parametrize("fresh", [False, True])
def test_l4_cmd_fire_await(
    spy: list[dict[str, Any]], env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fresh: bool
) -> None:
    gid, token = _claimable(env, fresh=fresh)
    _register_env(monkeypatch, env)
    monkeypatch.setattr(cli, "Store", lambda: Store(env["tmp"] / "state.db"))
    seen: dict[str, Any] = {}

    def fake_exec(_file: str, argv: list[str]) -> None:
        seen["argv"] = list(argv)
        seen["env"] = dict(os.environ)

    monkeypatch.setattr(os, "execvp", fake_exec)
    assert cli.cmd_fire_await(argparse.Namespace(group_id=gid, token=token)) == 0
    assert spy and seen["env"][accounts.TITLE_VAR] == "1"
    if fresh:  # a NEW session (pre-assigned id, tp#2170 B3b): no name to carry
        assert seen["argv"][0] == "claude" and "--name" not in seen["argv"]
    else:
        assert _has_name(seen["argv"])


def test_l5_cmd_start_job(
    spy: list[dict[str, Any]], job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")
    seen = _capture_exec(monkeypatch)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=job, force=True, auto=False))
    argv = seen["argv"]
    assert spy and _has_name(argv) and "--session-id" in argv and "--model" in argv
    assert seen["stdin"].endswith("aim") and "--" not in argv  # prompt on stdin (L23)
    assert seen["env"][accounts.TITLE_VAR] == "1"


def test_l6_relaunch_command(spy: list[dict[str, Any]]) -> None:
    line = accounts.relaunch_command(accounts.LaunchTarget(""), "sid", "/repo", "go on")
    assert spy and FLAG_EXPORTS in line
    assert "claude --name 'voice bridge' --resume sid -- 'go on' )" in line


def test_l7_snapshot_restore(spy: list[dict[str, Any]], tmp_path: Path) -> None:
    pane = snapshot.SnapPane(kind="claude", cwd=str(tmp_path), session_id="sid")
    action = snapshot._claude_action(pane, lambda *_a: [])
    assert spy and action.command is not None
    assert FLAG_EXPORTS in action.command and "claude --name 'voice bridge'" in action.command


def test_l8_session_continue(
    spy: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = session_continue.build_command(session_continue.parse_args(["sid"]), "sid")
    assert spy and _has_name(argv) and argv[-1] == session_continue.DEFAULT_PROMPT
    # L8's env is inherited from the tab T4 opened: its typed prefix carries the var.
    seen = _tabs(monkeypatch)
    script = tmp_path / "claude-session-continue"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    assert terminal.resume_halted_in_new_tab(str(tmp_path), "sid", str(script), "")
    assert FLAG_EXPORTS in seen[0]


def test_no_site_hand_rolls_a_claude_argv() -> None:
    """Static guard: no module but the builder spells an interactive ``claude`` launch."""
    package = Path(launch_argv.__file__).parent
    offenders = []
    for module in sorted(package.rglob("*.py")):
        if module.name == "launch_argv.py":
            continue
        for number, line in enumerate(module.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            # An argv list, or a command string glued to an env prefix / `cd … &&`.
            # Headless calls (`--print` probe, `--version`) are not launches.
            headless = "--print" in code or "--version" in code
            hand_rolled = '["claude", "--' in code and not headless
            if hand_rolled or "&& claude --resume" in code or "}claude --resume" in code:
                offenders.append(f"{module.name}:{number}: {line.strip()}")
    assert not offenders, offenders


# --------------------------------------------------------------------------- tp#1056
FRONTMATTER_PROMPT = "---\ncreated: 2026-10-15\n---\nYou are the reviewer."
DASH_PROMPT = "-dash first line\nrest"


def test_builder_puts_a_dash_prompt_behind_the_end_of_options_marker() -> None:
    """A prompt opening with ``---`` must never be parsed as a claude option (tp#1056)."""
    argv = launch_argv.claude_argv(session_id="s1", model="m", name="", prompt=DASH_PROMPT)
    assert argv[-2:] == ["--", DASH_PROMPT] and argv.count("--") == 1
    argv = launch_argv.claude_argv(resume="s1", name="", prompt=FRONTMATTER_PROMPT)
    assert argv == ["claude", "--resume", "s1", "--", FRONTMATTER_PROMPT]
    # Only the prompt sits after the marker: every option comes before it.
    tail = argv[argv.index("--") + 1 :]
    assert tail == [FRONTMATTER_PROMPT]


def test_builder_without_prompt_adds_no_marker() -> None:
    assert "--" not in launch_argv.claude_argv(resume="s1", name="")
    assert "--" not in launch_argv.claude_argv(session_id="s1", model="m", name="")


def test_typed_command_line_keeps_a_dash_prompt_after_the_marker() -> None:
    argv = launch_argv.claude_argv(resume="sid", name="", prompt=FRONTMATTER_PROMPT)
    line = launch_argv.claude_command(accounts.LaunchTarget(""), argv, cwd="/r")
    words = shlex.split(line.rsplit("cd /r && ", 1)[1])
    assert words == ["claude", "--resume", "sid", "--", FRONTMATTER_PROMPT]


def test_start_job_with_a_frontmatter_prompt_execs_it_after_the_marker(
    spy: list[dict[str, Any]], job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store() as store:
        store.update_fields(job, prompt=FRONTMATTER_PROMPT)
    monkeypatch.setenv("CCC_START_JOB_HEADLESS", "1")
    seen = _capture_exec(monkeypatch)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=job, force=True, auto=False))
    argv = seen["argv"]
    # stdin carries the prompt (tp#1681 L23): a leading `---` can never be read as an option
    assert spy and "--" not in argv and seen["stdin"].endswith(FRONTMATTER_PROMPT)
    assert not any(FRONTMATTER_PROMPT in part for part in argv)


def _fake_log_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out = tmp_path / "calls.txt"
    fake = tmp_path / "ai-log-call"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {out}\nexit 7\n', encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("AI_LOG_CALL_BIN", str(fake))
    monkeypatch.delenv("AI_JOB", raising=False)
    monkeypatch.setenv("XPC_SERVICE_NAME", "0")
    return out


def test_apikey_launch_files_a_session_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _fake_log_call(tmp_path, monkeypatch)
    exe = tmp_path / "claude-apikey.py"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr("command_center.config.resolve_launch_profile", lambda _l: str(exe))
    argv = launch_argv.profile_argv(["claude", "--resume", "sid-1"], "apiwork")
    assert argv[0] == str(exe)  # exit 7 of the claim is ignored
    assert out.read_text(encoding="utf-8").split() == [
        "session",
        "-s",
        "sid-1",
        "-j",
        "-p",
        "ccc-apikey",
    ]  # fmt: skip  (the empty job argument vanishes in the fake's echo)


def test_other_profiles_and_missing_binary_file_no_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _fake_log_call(tmp_path, monkeypatch)
    other = tmp_path / "claude-other"
    other.write_text("#!/bin/sh\n", encoding="utf-8")
    other.chmod(0o755)
    monkeypatch.setattr("command_center.config.resolve_launch_profile", lambda _l: str(other))
    launch_argv.profile_argv(["claude", "--session-id", "sid-2"], "p")
    assert not out.exists()
    assert not launch_argv.claim_apikey_session("", "/x/claude-apikey.py")
    monkeypatch.setenv("AI_LOG_CALL_BIN", str(tmp_path / "missing"))
    assert not launch_argv.claim_apikey_session("sid-3", "/x/claude-apikey.py")
