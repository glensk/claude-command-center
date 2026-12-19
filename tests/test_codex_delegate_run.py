"""codex-in-claude.

The delegate command, effort and timeouts, exec, markers, pick and job launch.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from types import ModuleType

import pytest

from command_center import codex_launch
from command_center.models import job_launch_prefix
from command_center.store import Store


def _write_codex_config(home: Path, *, hardened_rw: bool) -> Path:
    """Write a minimal ``$CODEX_HOME/config.toml``; *hardened_rw* adds the write profile."""
    home.mkdir(parents=True, exist_ok=True)
    text = (
        'default_permissions = "hardened-ro"\n\n[permissions.hardened-ro]\nextends = ":read-only"\n'
    )
    if hardened_rw:
        text += '\n[permissions.hardened-rw]\nextends = ":workspace"\n'
    path = home / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------- delegate run (no live codex) --------------------------- #
def _ns(**kw: object) -> argparse.Namespace:
    base = {
        "prompt": "do x",
        "write": False,
        "scout": False,
        "cwd": None,
        "round": 1,
        "feedback": None,
        "model": None,
        "effort": None,
        "timeout": 600,
        "idle_timeout": 0,  # unit tests: no stall watchdog
        # 0 disables the flock concurrency gate (limit <= 0 short-circuits in
        # _concurrency_slot), so these unit tests never touch the real slot dir.
        "max_concurrent": 0,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def test_delegate_prints_model_first_and_assembles_cmd(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        out_path = cmd[cmd.index("-o") + 1]  # codex writes its final message here
        Path(out_path).write_text("### SELF-CHECK\nok\n### DIFF\n```diff\n```\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    rc = cic.cmd_delegate(_ns())
    out = capsys.readouterr().out
    cmd = captured["cmd"]
    assert rc == cic.EX_OK
    assert out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"  # guaranteed 1st line
    assert Path(cmd[0]).name == "codex" and cmd[1] == "exec"  # resolved binary, not bare argv0
    # Named permission profile, never the legacy sandbox flag (which drops its deny rules).
    assert 'default_permissions="hardened-ro"' in cmd
    assert "-s" not in cmd and "--sandbox" not in cmd
    # The workspace root is always explicit; this repo IS a git work tree, so no opt-out.
    assert cmd[cmd.index("-C") + 1] == str(Path.cwd().resolve())
    assert "--skip-git-repo-check" not in cmd
    assert "-m" in cmd and "gpt-5.6-sol" in cmd


def test_delegate_records_cost_snapshots_and_purpose_without_stdout_preamble(
    cic: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshots = iter(
        [
            {"300": {"used_percent": 10.0, "resets_at": 2_000_100_000}},
            {"300": {"used_percent": 11.5, "resets_at": 2_000_100_000}},
        ]
    )

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "codex_cost_snapshot", lambda *_a, **_k: next(snapshots))
    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    assert cic.cmd_delegate(_ns(purpose="debate")) == cic.EX_OK
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"
    rows = [
        json.loads(line)
        for line in cic.codex_cost_history_path().read_text(encoding="utf-8").splitlines()
    ]
    assert rows == [
        {
            "ts": rows[0]["ts"],
            "purpose": "debate",
            "model": "gpt-5.6-sol",
            "effort": "xhigh",
            "before": {"300": {"used_percent": 10.0, "resets_at": 2_000_100_000}},
            "after": {"300": {"used_percent": 11.5, "resets_at": 2_000_100_000}},
            # The seat that billed the run: $CODEX_HOME here is a tmp dir ccc does not
            # know, so it is the "explicit" seat rather than a registered label.
            "seat": "explicit",
            # The ledger line's attempt identity (tp#2672 B3).
            "attempt_id": rows[0]["attempt_id"],
        }
    ]
    assert len(rows[0]["attempt_id"]) == 32


def test_delegate_parser_purpose_defaults_and_override(cic: ModuleType) -> None:
    parser = cic.build_parser()
    assert parser.parse_args(["delegate", "x"]).purpose == "delegate"
    assert parser.parse_args(["delegate", "--purpose", "review", "x"]).purpose == "review"


def test_delegate_write_mode_uses_the_hardened_rw_profile(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A write round runs under [permissions.hardened-rw] — never legacy workspace-write."""
    captured: dict[str, list[str]] = {}
    _write_codex_config(tmp_path / "codex", hardened_rw=True)

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("done", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    monkeypatch.setattr(cic, "_git_status", lambda _cwd: [])
    assert cic.cmd_delegate(_ns(write=True)) == cic.EX_OK
    assert 'default_permissions="hardened-rw"' in captured["cmd"]
    assert "workspace-write" not in captured["cmd"]
    assert "-s" not in captured["cmd"] and "--sandbox" not in captured["cmd"]


def test_delegate_write_refuses_without_a_hardened_rw_profile(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No [permissions.hardened-rw] in the active CODEX_HOME ⇒ exit 2, codex never runs."""
    _write_codex_config(tmp_path / "codex", hardened_rw=False)

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch without a write profile")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic.cmd_delegate(_ns(write=True)) == cic.EX_USAGE


def test_delegate_scout_is_readonly_plan(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """--scout forces read-only (even with --write) and uses the PLAN contract, no diff."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["stdin"] = [str(kwargs.get("stdin_text") or "")]
        Path(cmd[cmd.index("-o") + 1]).write_text("### PLAN\n1. ...", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # scout wins over write → the read-only profile, and the prompt is the scout contract
    assert cic.cmd_delegate(_ns(scout=True, write=True)) == cic.EX_OK
    assert 'default_permissions="hardened-ro"' in captured["cmd"]
    assert 'default_permissions="hardened-rw"' not in captured["cmd"]
    # The prompt travels on stdin (argv ends with "-"), never in argv.
    assert captured["cmd"][-1] == "-"
    prompt = captured["stdin"][0]
    assert "SCOUTING" in prompt and "### PLAN" in prompt and "NOT write" in prompt


def test_delegate_effort(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # no -e flag -> the config-default effort (xhigh) resolves, so the -c override IS
    # passed and the first line reflects it (shown_effort comes from config, not catalog).
    assert cic.cmd_delegate(_ns()) == cic.EX_OK
    assert "model_reasoning_effort=xhigh" in " ".join(captured["cmd"])
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort xhigh)"
    # explicit -e high -> passed through and reflected in the first line
    assert cic.cmd_delegate(_ns(effort="high")) == cic.EX_OK
    assert "model_reasoning_effort=high" in " ".join(captured["cmd"])
    assert capsys.readouterr().out.splitlines()[0] == "model: gpt-5.6-sol (effort high)"


def test_set_get_effort(cic: ModuleType) -> None:
    """set-effort persists a valid level; a fresh config resolves to the xhigh base default.

    'default' clears the explicit key by writing an explicit ``"effort": null`` that
    overrides the xhigh base default in load_config's ``base.update(data)``, so
    resolve_effort then returns None (not xhigh).
    """
    assert cic.resolve_effort() == "xhigh"
    cic.cmd_set_effort(argparse.Namespace(level="high"))
    assert cic.resolve_effort() == "high"
    cic.cmd_set_effort(argparse.Namespace(level="default"))
    assert cic.resolve_effort() is None


def test_delegate_exit_codes(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_notfound(*_: object, **__: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(cic, "_exec_codex", raise_notfound)
    assert cic.cmd_delegate(_ns()) == cic.EX_NO_CODEX

    def raise_timeout(*_: object, **__: object) -> None:
        raise subprocess.TimeoutExpired("codex", 1)

    monkeypatch.setattr(cic, "_exec_codex", raise_timeout)
    assert cic.cmd_delegate(_ns()) == cic.EX_TIMEOUT

    def raise_stalled(*_: object, **__: object) -> None:
        raise cic.CodexStalledError(120, "codex› last thing it said\n")

    monkeypatch.setattr(cic, "_exec_codex", raise_stalled)
    assert cic.cmd_delegate(_ns()) == cic.EX_TIMEOUT

    assert cic.cmd_delegate(_ns(model="bogus")) == cic.EX_INVALID_MODEL
    assert cic.cmd_delegate(_ns(prompt="   ")) == cic.EX_USAGE


# --------------------------- timeouts / budget / supervision --------------------------- #
def test_effective_timeout_scales_with_effort(cic: ModuleType) -> None:
    assert cic._effective_timeout(None, "low") == 600
    assert cic._effective_timeout(None, "medium") == 900
    assert cic._effective_timeout(None, "high") == 1500
    assert cic._effective_timeout(None, "xhigh") == 2700
    assert cic._effective_timeout(None, "unknown") == 900  # falls back to medium
    assert cic._effective_timeout(42, "xhigh") == 42  # explicit -t always wins
    assert cic._effective_timeout(0, "xhigh") == 0  # -t 0 = no wall limit


def test_prompt_unlimited_wall_note(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, budget_minutes=None, idle_minutes=15
    )
    assert "no hard wall-clock limit" in prompt
    assert "~15 minutes with NO output" in prompt


def test_prompt_repo_map_injected(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, repo_map="REPO MAP (test):\nbin/ (9 files)"
    )
    assert "REPO MAP (test):" in prompt
    assert prompt.index("REPO MAP") < prompt.index("TASK:")


def test_repo_map_prefers_repo_scope_short(cic: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "repo_scope_short.md").write_text("# myrepo\nDoes things.", encoding="utf-8")
    result = cic._repo_map(str(tmp_path))
    assert result is not None and "Does things." in result and "repo_scope_short" in result
    assert cic._repo_map(None) is None


def test_repo_map_git_fallback(cic: ModuleType, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "top.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    result = cic._repo_map(str(tmp_path))
    assert result is not None and "pkg/ (1 files)" in result and "top.py" in result


def test_session_id_of(cic: ModuleType) -> None:
    banner = "model: gpt-5.6-sol\nsession id: 019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd\n----\n"
    assert cic._session_id_of(banner) == "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    assert cic._session_id_of("no session here") is None


def test_delegate_resume_assembles_resume_cmd(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, list[str]] = {}
    uuid = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        Path(cmd[cmd.index("-o") + 1]).write_text("resumed ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", f"session id: {uuid}\n")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # Only a session THIS policy journalled may be resumed (same root, same mode).
    codex_launch.record_launch(uuid, str(Path.cwd().resolve()), write=False)
    assert cic.cmd_delegate(_ns(resume=uuid)) == cic.EX_OK
    cmd = captured["cmd"]
    assert Path(cmd[0]).name == "codex" and cmd[1:4] == ["exec", "resume", uuid]
    assert "-s" not in cmd  # permissions inherited from the resumed session
    out = capsys.readouterr().out
    assert "### SESSION" in out and uuid in out  # session id reported for the next round


def test_delegate_resume_refuses_unknown_and_mode_mismatch(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unjournalled id, and a read session asked to resume in write mode, both refuse."""

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on a refused resume")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    _write_codex_config(tmp_path / "codex", hardened_rw=True)
    unknown = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    assert cic.cmd_delegate(_ns(resume=unknown)) == cic.EX_USAGE
    codex_launch.record_launch(unknown, str(Path.cwd().resolve()), write=False)
    assert cic.cmd_delegate(_ns(resume=unknown, write=True)) == cic.EX_USAGE


def test_delegate_runs_lists_live_and_cleans_dead(
    cic: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CODEX_IN_CLAUDE_RUNS_DIR", str(tmp_path))
    live = {
        "pid": os.getpid(),
        "model": "m",
        "effort": "e",
        "repo": "/r",
        "elapsed_s": 61,
        "idle_s": 2,
        "lines": 10,
        "last_line": "editing",
    }
    (tmp_path / "live.json").write_text(json.dumps(live), encoding="utf-8")
    dead = dict(live, pid=99999999)
    (tmp_path / "dead.json").write_text(json.dumps(dead), encoding="utf-8")
    assert cic.cmd_runs(argparse.Namespace(json=False)) == cic.EX_OK
    out = capsys.readouterr().out
    assert f"pid {os.getpid()}" in out and "1m01s" in out and "editing" in out
    assert "99999999" not in out
    assert not (tmp_path / "dead.json").exists()  # stale heartbeat cleaned


def test_repo_map_explicit_file_wins(cic: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "repo_scope_short.md").write_text("auto map", encoding="utf-8")
    curated = tmp_path / "curated.md"
    curated.write_text("curated context only", encoding="utf-8")
    result = cic._repo_map(str(tmp_path), explicit=str(curated))
    assert result is not None and "curated context only" in result and "auto map" not in result
    # unreadable explicit file -> warning path, no map, no crash
    assert cic._repo_map(str(tmp_path), explicit=str(tmp_path / "missing.md")) is None


def test_delegate_show_prompt_dry_run(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on --show-prompt")

    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic.cmd_delegate(_ns(show_prompt=True, prompt="do the thing")) == cic.EX_OK
    out = capsys.readouterr().out
    assert "### DRY RUN" in out and "do the thing" in out and " exec " in out


def test_delegate_show_prompt_without_a_seat_uses_the_effective_home(
    cic: ModuleType,  # pylint: disable=redefined-outer-name  # the pytest fixture
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No eligible seat: the dry run reads the profile from the runner's effective home.

    ``codex_launch`` is a leaf (tp#2527) whose own default is ``~/.codex``; the runner
    passes its seat-routed home (here the pin) so the ``--write`` preview still finds the
    write profile that only that home declares.
    """

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("codex must not launch on --show-prompt")

    fake_home = tmp_path / "home"
    _write_codex_config(fake_home / ".codex", hardened_rw=False)  # ~/.codex: no rw profile
    effective = tmp_path / "pinned-seat"
    _write_codex_config(effective, hardened_rw=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(cic, "codex_homes_in_order", lambda *_a, **_k: [])
    monkeypatch.setattr(cic, "pinned_codex_home", lambda: effective)
    monkeypatch.setattr(cic, "_exec_codex", boom)
    assert cic._effective_codex_home() == effective
    args = _ns(show_prompt=True, write=True, cwd=str(repo), prompt="do the thing")
    assert cic.cmd_delegate(args) == cic.EX_OK
    out = capsys.readouterr().out
    assert "seat: (no eligible seat)" in out
    assert "hardened-rw" in out and "do the thing" in out


def test_delegate_pointer_hint_for_xhigh(
    cic: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    # config default resolves to xhigh, task has a file:line pointer -> hint
    assert cic.cmd_delegate(_ns(prompt="fix bin/tool.py:82 crash")) == cic.EX_OK
    assert "consider -e high" in capsys.readouterr().err
    # explicit effort chosen -> the caller decided; no second-guessing
    assert cic.cmd_delegate(_ns(prompt="fix bin/tool.py:82 crash", effort="xhigh")) == cic.EX_OK
    assert "consider -e high" not in capsys.readouterr().err


def test_exec_codex_writes_and_retains_final_heartbeat(cic: ModuleType, tmp_path: Path) -> None:
    """The heartbeat exists while codex runs and STAYS as a final ``ended`` record afterwards."""
    import threading

    fake = _fake_codex(tmp_path, "sleep 2\nexit 0\n")
    hb = tmp_path / "hb.json"
    seen: list[bool] = []

    def watch() -> None:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if hb.exists():
                seen.append(True)
                return
            time.sleep(0.05)

    watcher = threading.Thread(target=watch)
    watcher.start()
    result = cic._exec_codex(
        [fake],
        env=dict(os.environ),
        timeout=0,
        idle_timeout=0,
        heartbeat_path=hb,
        heartbeat_meta={"model": "m"},
    )
    watcher.join()
    assert result.returncode == 0
    assert seen == [True]  # heartbeat existed while running (also proves -t 0 works)
    final = json.loads(hb.read_text(encoding="utf-8"))  # retained: normal completion is visible
    assert final["ended"] and final["child_state"] == "gone"
    assert final["schema_version"] == 1 and final["tool"] == "codex"


def test_prompt_time_budget_note(cic: ModuleType) -> None:
    prompt = cic._build_delegate_prompt(
        "do x", write=True, feedback=None, round_no=1, budget_minutes=45, idle_minutes=15
    )
    assert "TIME BUDGET: ~45 minutes" in prompt
    assert "~15 minutes with NO output" in prompt
    assert "open those FIRST" in prompt
    # no budget -> no note (back-compat for direct callers)
    bare = cic._build_delegate_prompt("do x", write=True, feedback=None, round_no=1)
    assert "TIME BUDGET" not in bare


def _fake_codex(tmp_path: Path, body: str) -> str:
    """An executable stand-in for the codex CLI."""
    script = tmp_path / "fake-codex.sh"
    script.write_text("#!/bin/bash\n" + body)
    script.chmod(0o755)
    return str(script)


def _wait_gone(pids: list[int], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        if not alive:
            return True
        time.sleep(0.1)
    return False


def test_exec_codex_wall_timeout_kills_process_tree(cic: ModuleType, tmp_path: Path) -> None:
    """On wall timeout the WHOLE group dies — including the fixer's own children."""
    pidfile = tmp_path / "pids"
    fake = _fake_codex(tmp_path, f'sleep 300 &\necho "$$ $!" > "{pidfile}"\nsleep 300\n')
    with pytest.raises(subprocess.TimeoutExpired):
        cic._exec_codex([fake], env=dict(os.environ), timeout=2, idle_timeout=0)
    pids = [int(p) for p in pidfile.read_text().split()]
    assert len(pids) == 2 and _wait_gone(pids)


def test_exec_codex_idle_watchdog_kills_stalled_run(cic: ModuleType, tmp_path: Path) -> None:
    """A run that goes silent is killed by the idle watchdog, tree and all."""
    pidfile = tmp_path / "pids"
    fake = _fake_codex(
        tmp_path,
        f'sleep 300 &\necho "$$ $!" > "{pidfile}"\necho "one line then silence"\nsleep 300\n',
    )
    with pytest.raises(cic.CodexStalledError):
        cic._exec_codex([fake], env=dict(os.environ), timeout=60, idle_timeout=1)
    pids = [int(p) for p in pidfile.read_text().split()]
    assert len(pids) == 2 and _wait_gone(pids)


def test_exec_codex_happy_path_captures_output(cic: ModuleType, tmp_path: Path) -> None:
    fake = _fake_codex(tmp_path, 'echo "reply on stdout"\necho "progress" >&2\nexit 0\n')
    result = cic._exec_codex([fake], env=dict(os.environ), timeout=30, idle_timeout=0)
    assert result.returncode == 0
    assert "reply on stdout" in result.stdout
    assert "progress" in result.stderr


# --------------------------- skill/command description markers --------------------------- #
_BLOCK_SKILL = """---
name: codex-debate
description: >-
  Run a bounded debate. Use in mode=plan to stress-test a plan (hooks: a PLAN*.md
  write) and in mode=diagnose otherwise.
---

# body
"""


_INLINE_CMD = """---
description: Delegate a task to Codex (Codex implements; Claude reviews) — saves tokens.
argument-hint: "[--write] <task>"
---

body
"""


def _surfaces(cic: ModuleType, tmp_path: Path) -> tuple[Path, Path]:
    """Create fake skill + command surfaces under the tmp CLAUDE_CONFIG_DIR."""
    del tmp_path
    home = cic.claude_home()
    skill = home / "skills" / "codex-debate" / "SKILL.md"
    cmd = home / "commands" / "codex-implement-task-and-claude-review.md"
    for path, text in ((skill, _BLOCK_SKILL), (cmd, _INLINE_CMD)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return skill, cmd


def test_marker_prefixes_block_and_inline_descriptions(cic: ModuleType, tmp_path: Path) -> None:
    """Both YAML shapes get the marker as a *prefix*; the inline one is quoted (YAML-safe)."""
    skill, cmd = _surfaces(cic, tmp_path)
    cic.save_config({"default": "gpt-5.6-sol", "effort": "xhigh"})
    rows = cic.sync_markers()
    assert {status for status, _, _ in rows if status != "missing"} == {"updated"}
    assert "  [codex gpt-5.6-sol effort=xhigh] Run a bounded debate." in skill.read_text()
    # inline value must be double-quoted, else a leading '[' reads as a YAML flow sequence
    line = next(ln for ln in cmd.read_text().splitlines() if ln.startswith("description:"))
    assert line == (
        'description: "[codex gpt-5.6-sol effort=xhigh] Delegate a task to Codex '
        '(Codex implements; Claude reviews) — saves tokens."'
    )


def test_marker_is_idempotent_and_replaces_stale(cic: ModuleType, tmp_path: Path) -> None:
    """Re-syncing never stacks markers; a model change rewrites the existing one in place."""
    skill, cmd = _surfaces(cic, tmp_path)
    cic.save_config({"default": "gpt-5.6-sol", "effort": "xhigh"})
    cic.sync_markers()
    first = (skill.read_text(), cmd.read_text())
    assert {s for s, _, _ in cic.sync_markers() if s != "missing"} == {"ok"}  # no-op re-run
    assert (skill.read_text(), cmd.read_text()) == first

    cic.save_config({"default": "gpt-5.4", "effort": "low"})
    assert {s for s, _, _ in cic.sync_markers() if s != "missing"} == {"updated"}
    for text in (skill.read_text(), cmd.read_text()):
        assert text.count("[codex ") == 1
        assert "[codex gpt-5.4 effort=low]" in text
        assert "gpt-5.6-sol" not in text


def test_set_model_syncs_descriptions(cic: ModuleType, tmp_path: Path) -> None:
    """The whole point: changing the model updates what /codex… help will show."""
    skill, _cmd = _surfaces(cic, tmp_path)
    assert cic.cmd_set_model(argparse.Namespace(slug="gpt-5.4", for_command="all")) == cic.EX_OK
    assert "[codex gpt-5.4 effort=xhigh]" in skill.read_text()
    assert cic.cmd_set_effort(argparse.Namespace(level="medium")) == cic.EX_OK
    assert "[codex gpt-5.4 effort=medium]" in skill.read_text()


def test_sync_check_reports_drift_without_writing(cic: ModuleType, tmp_path: Path) -> None:
    skill, _cmd = _surfaces(cic, tmp_path)
    before = skill.read_text()
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == 1  # stale
    assert skill.read_text() == before  # --check never writes
    assert cic.cmd_sync_skills(argparse.Namespace(check=False)) == cic.EX_OK
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == cic.EX_OK  # now current


def test_sync_tolerates_missing_and_unparsable_surfaces(cic: ModuleType, tmp_path: Path) -> None:
    """A file with no frontmatter is an error row, not a traceback; absent files are 'missing'."""
    skill, _cmd = _surfaces(cic, tmp_path)
    skill.write_text("no frontmatter here\n", encoding="utf-8")
    rows = dict((path, status) for status, path, _ in cic.sync_markers())
    assert rows[skill] == "error"
    assert cic.cmd_sync_skills(argparse.Namespace(check=True)) == cic.EX_USAGE
    missing = cic.claude_home() / "commands" / "codex-debate.md"
    assert rows[missing] == "missing"


def test_marker_falls_back_when_effort_unknown(cic: ModuleType) -> None:
    """An unknown slug has no catalog effort — the marker drops the effort= part, no '?'."""
    cic.save_config({"default": "mystery-model", "effort": None})
    assert cic.marker_for("debate") == "[codex mystery-model]"


def test_pick_refuses_without_a_tty(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic.sys.stdin, "isatty", lambda: False, raising=False)
    ns = argparse.Namespace(for_command=None, refresh=False)
    assert cic.cmd_pick(ns) == cic.EX_USAGE


def test_pick_sets_the_chosen_model(cic: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *_: "3")  # gpt-5.4 in _FAKE_CATALOG order
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_OK
    assert cic.resolve_model("debate") == "gpt-5.4"
    # empty input keeps the current model
    monkeypatch.setattr("builtins.input", lambda *_: "")
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_OK
    assert cic.resolve_model("debate") == "gpt-5.4"
    # out-of-range is a usage error, not a crash
    monkeypatch.setattr("builtins.input", lambda *_: "99")
    assert cic.cmd_pick(argparse.Namespace(for_command="debate", refresh=False)) == cic.EX_USAGE


# --------------------------- future-job launch wiring --------------------------- #
def test_job_launch_prefix() -> None:
    """A codex job prefixes its launch prompt with the slash command (claude job = no prefix)."""
    assert job_launch_prefix("claude") == ""
    assert job_launch_prefix("codex") == "/codex-implement-task-and-claude-review "
    assert job_launch_prefix("codex-write") == "/codex-implement-task-and-claude-review --write "


def test_create_draft_job_type_roundtrip_and_coercion(tmp_path: Path) -> None:
    """A draft stores its job_type, defaults to 'claude', and coerces unknown values."""
    store = Store(tmp_path / "s.db")
    assert store.create_draft("a", "/r", "aim", job_type="codex").job_type == "codex"
    assert store.create_draft("b", "/r", "aim").job_type == "claude"  # default
    assert store.create_draft("c", "/r", "aim", job_type="garbage").job_type == "claude"  # coerced
    got = store.get("a")
    assert got is not None and got.job_type == "codex"  # persisted across read
