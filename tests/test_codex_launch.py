"""Tests for the single codex launch policy (:mod:`command_center.codex_launch`).

No live Codex call anywhere: the binary is faked on ``PATH`` and ``_exec_codex`` is
monkeypatched, so these only ever exercise argv construction, the refusals, and the
session journal.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest
from runnerstub import _capture_exec

from command_center import codex_launch

_FAKE_CATALOG = [
    {"slug": "gpt-5.6-sol", "visibility": "list", "default_reasoning_level": "medium"},
]


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #
def _git_repo(path: Path) -> Path:
    """Initialise a throwaway git work tree at *path* and return it."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _old_writing_session(
    home: Path, session_id: str, root: Path, *, ts: int = 10, **fields: object
) -> None:
    """Journal a session the way the removed writing mode did."""
    row = {"ts": ts, "session_id": session_id, "resolved_cwd": str(root), "write": True}
    row |= {"permission_profile": "hardened-rw"} | fields
    with codex_launch.journal_path(home).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _measurable_seat(home: Path) -> None:
    """Make *home* look like a LOGGED-IN seat with a fresh weekly reading.

    A fixture home that stands in for a real login needs an ``auth.json`` and one populated
    ``rate_limits`` event — otherwise the launch-policy tests fail on routing instead of on
    what they assert.
    """
    now = int(time.time())
    (home / "auth.json").write_text("{}", encoding="utf-8")
    day = home / "sessions" / "2026" / "09" / "09"
    day.mkdir(parents=True, exist_ok=True)
    (day / "rollout-fixture.jsonl").write_text(
        json.dumps(
            {
                "type": "event_msg",
                "timestamp": now,
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": 5.0,
                            "resets_at": now + 3600,
                            "window_minutes": 300,
                        },
                        "secondary": {
                            "used_percent": 5.0,
                            "resets_at": now + 5 * 86400,
                            "window_minutes": 10080,
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _write_config(home: Path, *, mcp: tuple[str, ...] = ()) -> Path:
    """Write a minimal ``$CODEX_HOME/config.toml`` and return the home dir."""
    home.mkdir(parents=True, exist_ok=True)
    _measurable_seat(home)
    text = (
        'default_permissions = "hardened-ro"\n\n[permissions.hardened-ro]\nextends = ":read-only"\n'
    )
    for name in mcp:
        text += f'\n[mcp_servers.{name}]\ncommand = "/bin/echo"\n'
    (home / "config.toml").write_text(text, encoding="utf-8")
    return home


@pytest.fixture(name="codex_home")
def _codex_home_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway ``CODEX_HOME`` with a read-only profile and no MCP servers."""
    home = _write_config(tmp_path / "codex-home")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.fixture(name="fake_codex")
def _fake_codex_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake ``codex`` executable first on ``PATH`` (never invoked, only resolved)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    binary = bindir / "codex"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return binary


@pytest.fixture(name="delegate_cmd")
def _delegate_cmd_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_codex: Path
) -> Callable[..., list[str] | int]:
    """Run ``cmd_delegate`` with codex faked out; return its argv (or the exit code)."""
    import command_center.codex_in_claude as cic

    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "cic-config.json"))
    monkeypatch.setattr(cic, "list_models", lambda **_: list(_FAKE_CATALOG))
    captured = _capture_exec(monkeypatch)

    def run(**kw: object) -> list[str] | int:
        args = argparse.Namespace(
            prompt="do x",
            write=False,
            scout=False,
            cwd=None,
            round=1,
            feedback=None,
            model=None,
            effort=None,
            timeout=600,
            idle_timeout=0,
            max_concurrent=0,  # 0 disables the flock gate (never touches the real slot dir)
            no_repo_map=True,
        )
        for key, value in kw.items():
            setattr(args, key, value)
        rc = cic.cmd_delegate(args)
        return captured["cmd"] if rc == cic.EX_OK else rc

    return run


def _engine() -> ModuleType:
    import command_center.codex_in_claude as cic

    return cic


# --------------------------------------------------------------------------- #
# resolve_codex
# --------------------------------------------------------------------------- #
def test_resolve_codex_finds_the_binary(fake_codex: Path) -> None:
    assert Path(codex_launch.resolve_codex()).resolve() == fake_codex.resolve()


def test_resolve_codex_missing_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_launch.shutil, "which", lambda _name: None)
    with pytest.raises(codex_launch.CodexMissing, match="not found on PATH"):
        codex_launch.resolve_codex()


# --------------------------------------------------------------------------- #
# resolve_workdir
# --------------------------------------------------------------------------- #
def test_resolve_workdir_explicit_git_repo(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    got = codex_launch.resolve_workdir(str(repo))
    assert got.path == repo.resolve() and got.path.is_absolute()
    assert got.skip_git_check is False
    assert os.fspath(got) == str(repo.resolve()) and str(got) == str(repo.resolve())


def test_resolve_workdir_implicit_cwd_inside_a_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    monkeypatch.chdir(sub)
    got = codex_launch.resolve_workdir(None)
    assert got.path == sub.resolve() and got.skip_git_check is False


def test_resolve_workdir_implicit_non_git_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    with pytest.raises(codex_launch.CodexLaunchError, match="not inside a git work tree"):
        codex_launch.resolve_workdir(None)


def test_resolve_workdir_explicit_non_git_is_accepted_with_skip_flag(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    got = codex_launch.resolve_workdir(str(plain))
    assert got.path == plain.resolve() and got.skip_git_check is True


def test_resolve_workdir_refuses_home_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _git_repo(home)  # even a git HOME is refused — it is still the whole account
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(codex_launch.CodexLaunchError, match=r"rooted at \$HOME"):
        codex_launch.resolve_workdir(str(home))


def test_resolve_workdir_refuses_an_ancestor_of_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = _git_repo(tmp_path / "users")
    home = parent / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(codex_launch.CodexLaunchError, match="CONTAINS .HOME"):
        codex_launch.resolve_workdir(str(parent))


def test_resolve_workdir_refuses_a_symlink_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked path to $HOME resolves to $HOME — the guard must not be side-steppable."""
    home = _git_repo(tmp_path / "home")
    monkeypatch.setenv("HOME", str(home))
    link = tmp_path / "shortcut"
    link.symlink_to(home, target_is_directory=True)
    with pytest.raises(codex_launch.CodexLaunchError, match=r"rooted at \$HOME"):
        codex_launch.resolve_workdir(str(link))


def test_resolve_workdir_refuses_a_missing_or_non_directory_root(tmp_path: Path) -> None:
    with pytest.raises(codex_launch.CodexLaunchError, match="does not resolve"):
        codex_launch.resolve_workdir(str(tmp_path / "nope"))
    file = tmp_path / "a.txt"
    file.write_text("x", encoding="utf-8")
    with pytest.raises(codex_launch.CodexLaunchError, match="is not a directory"):
        codex_launch.resolve_workdir(str(file))


# --------------------------------------------------------------------------- #
# permission_args / mcp_disable_args
# --------------------------------------------------------------------------- #
def test_permission_args_read_is_the_hardened_ro_profile(codex_home: Path) -> None:
    assert codex_launch.permission_args() == ["-c", 'default_permissions="hardened-ro"']
    assert "-s" not in codex_launch.permission_args()


def test_mcp_disable_args_lists_every_configured_server(tmp_path: Path) -> None:
    assert codex_launch.mcp_disable_args(_write_config(tmp_path / "none")) == []
    home = _write_config(tmp_path / "two", mcp=("zeta", "alpha"))
    assert codex_launch.mcp_disable_args(home) == [
        "-c",
        "mcp_servers.alpha.enabled=false",
        "-c",
        "mcp_servers.zeta.enabled=false",
    ]


def test_active_codex_home_prefers_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "seat"))
    assert codex_launch.active_codex_home() == tmp_path / "seat"
    assert codex_launch.journal_path() == tmp_path / "seat" / codex_launch.JOURNAL_NAME


def test_codex_launch_never_imports_codex_in_claude() -> None:
    """``codex_launch`` stays a leaf: no import of the runner, function bodies included.

    A function-local import still counts as a pylint ``cyclic-import`` edge (tp#2527),
    so the whole module tree is walked, not just the top level.
    """
    source = Path(codex_launch.__file__).read_text(encoding="utf-8")
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            offenders += [a.name for a in node.names if "codex_in_claude" in a.name]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if "codex_in_claude" in module:
                offenders.append(module)
            offenders += [a.name for a in node.names if a.name == "codex_in_claude"]
    assert not offenders


def test_active_codex_home_is_a_leaf_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset ``$CODEX_HOME`` → ``~/.codex``; a ``~``-relative value is expanded."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert codex_launch.active_codex_home() == Path.home() / ".codex"
    assert codex_launch.active_codex_home() == fake_home / ".codex"
    monkeypatch.setenv("CODEX_HOME", "~/x")
    assert codex_launch.active_codex_home() == Path("~/x").expanduser()
    assert codex_launch.active_codex_home() == fake_home / "x"


def test_resolve_resume_any_searches_the_callers_active_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``active=`` home is searched even when *homes* is empty and env points elsewhere."""
    repo = _git_repo(tmp_path / "repo")
    seat = tmp_path / "seat"
    seat.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    codex_launch.record_launch("only-here", str(repo), codex_home=seat, now=10)
    record, home = codex_launch.resolve_resume_any("only-here", homes={}, active=seat)
    assert record.session_id == "only-here"
    assert home == seat
    with pytest.raises(codex_launch.CodexLaunchError, match="no such session"):
        codex_launch.resolve_resume_any("only-here", homes={})


# --------------------------------------------------------------------------- #
# Session journal
# --------------------------------------------------------------------------- #
def test_journal_round_trip_and_permissions(codex_home: Path, tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    workdir = codex_launch.resolve_workdir(str(repo))
    record = codex_launch.record_launch("sess-1", workdir, now=1700)
    assert record is not None and record.resolved_cwd == str(repo.resolve())
    path = codex_launch.journal_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert row == {
        "permission_profile": "hardened-ro",
        "resolved_cwd": str(repo.resolve()),
        "session_id": "sess-1",
        "ts": 1700,
        "write": False,
    }
    _old_writing_session(codex_home, "sess-2", repo, ts=1800)
    got = codex_launch.read_journal()
    assert [r.session_id for r in got] == ["sess-1", "sess-2"]
    assert [r.write for r in got] == [False, True]  # an old writing line stays readable


def test_journal_ignores_blank_ids_and_corrupt_lines(codex_home: Path, tmp_path: Path) -> None:
    assert codex_launch.record_launch("  ", str(tmp_path)) is None
    path = codex_launch.journal_path()
    path.write_text('{"bad json\n{"ts": 1}\n{"session_id": "ok", "ts": 5}\n', encoding="utf-8")
    assert [r.session_id for r in codex_launch.read_journal()] == ["ok"]


def test_journal_missing_file_reads_empty(codex_home: Path) -> None:
    assert codex_launch.read_journal() == []


# --------------------------------------------------------------------------- #
# resolve_resume
# --------------------------------------------------------------------------- #
def test_resolve_resume_allows_a_matching_record(codex_home: Path, tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    codex_launch.record_launch("a", str(repo), now=10)
    codex_launch.record_launch("b", str(repo), now=20)
    assert codex_launch.resolve_resume_any("a")[0].session_id == "a"
    assert codex_launch.resolve_resume_any("last")[0].session_id == "b"


def test_resolve_resume_refuses_unknown_blank_and_empty_journal(codex_home: Path) -> None:
    with pytest.raises(codex_launch.CodexLaunchError, match="needs a codex session id"):
        codex_launch.resolve_resume_any("  ")
    with pytest.raises(codex_launch.CodexLaunchError, match="no such session"):
        codex_launch.resolve_resume_any("last")
    with pytest.raises(codex_launch.CodexLaunchError, match="no such session"):
        codex_launch.resolve_resume_any("ghost")


def test_resolve_resume_refuses_a_session_started_with_write_access(
    codex_home: Path, tmp_path: Path
) -> None:
    """A resume inherits the old permissions: any journal line that names write access counts,
    also under `last`, and also when a newer line of the same session does not."""
    repo = _git_repo(tmp_path / "repo")
    _old_writing_session(codex_home, "flag", repo, ts=10, permission_profile="")
    _old_writing_session(codex_home, "profile", repo, ts=20, write=False)
    for ref in ("flag", "profile", "last"):
        with pytest.raises(codex_launch.CodexLaunchError, match="started with write access"):
            codex_launch.resolve_resume_any(ref)
    codex_launch.record_launch("flag", str(repo), now=30)
    for ref in ("flag", "last"):
        with pytest.raises(codex_launch.CodexLaunchError, match="started with write access"):
            codex_launch.resolve_resume_any(ref)


def test_resolve_resume_refuses_a_root_that_no_longer_passes(
    codex_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded root is re-validated at resume time, not trusted from the journal."""
    home = _git_repo(tmp_path / "home")
    codex_launch.record_launch("moved", str(home))
    monkeypatch.setenv("HOME", str(home))  # the old root is $HOME today → refuse
    with pytest.raises(codex_launch.CodexLaunchError, match="no longer acceptable"):
        codex_launch.resolve_resume_any("moved")


# --------------------------------------------------------------------------- #
# argv construction through `codex-in-claude delegate`
# --------------------------------------------------------------------------- #
def test_argv_read_run_uses_profile_and_explicit_root(
    delegate_cmd: Callable[..., list[str] | int], codex_home: Path, tmp_path: Path
) -> None:
    repo = _git_repo(tmp_path / "repo")
    cmd = delegate_cmd(cwd=str(repo))
    assert isinstance(cmd, list)
    assert Path(cmd[0]).name == "codex" and cmd[1] == "exec"
    assert 'default_permissions="hardened-ro"' in cmd
    assert cmd[cmd.index("-C") + 1] == str(repo.resolve())
    assert "--skip-git-repo-check" not in cmd  # it IS a repo
    assert "-s" not in cmd and "--sandbox" not in cmd


@pytest.mark.usefixtures("codex_home")
@pytest.mark.parametrize("folder", ["main", "linked", "plain"])
@pytest.mark.parametrize("extra", [{}, {"show_prompt": True}, {"scout": True}])
def test_write_is_refused_in_every_folder(
    delegate_cmd: Callable[..., list[str] | int],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    folder: str,
    extra: dict[str, object],
) -> None:
    """--write edited files outside a worktree: it ends with exit 2, Codex is not started."""
    main = _git_repo(tmp_path / "main")
    (tmp_path / "plain").mkdir()
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath="]
    empty = ["commit", "-q", "--allow-empty", "-m", "init"]
    subprocess.run(["git", *ident, *empty], cwd=main, check=True)
    subprocess.run(
        ["git", *ident, "worktree", "add", "-q", str(tmp_path / "linked")], cwd=main, check=True
    )
    assert delegate_cmd(cwd=str(tmp_path / folder), write=True, **extra) == _engine().EX_USAGE
    got = capsys.readouterr()
    assert "no longer edits files" in got.err and "without --write" in got.err
    assert "DRY RUN" not in got.out
    assert not codex_launch.read_journal()


def test_resume_of_a_writing_session_is_refused_with_and_without_the_flag(
    delegate_cmd: Callable[..., list[str] | int], codex_home: Path, tmp_path: Path
) -> None:
    """Without --write the old session would still have its write access back."""
    _old_writing_session(codex_home, "rw", _git_repo(tmp_path / "repo"))
    for resume in ("rw", "last"):
        assert delegate_cmd(resume=resume) == _engine().EX_USAGE
        assert delegate_cmd(resume=resume, write=True) == _engine().EX_USAGE


def test_argv_explicit_non_git_root_adds_the_skip_flag(
    delegate_cmd: Callable[..., list[str] | int], codex_home: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    cmd = delegate_cmd(cwd=str(plain))
    assert isinstance(cmd, list)
    assert cmd[cmd.index("-C") + 1] == str(plain.resolve())
    assert "--skip-git-repo-check" in cmd


def test_argv_implicit_non_git_root_refuses(
    delegate_cmd: Callable[..., list[str] | int],
    codex_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    assert delegate_cmd() == _engine().EX_USAGE


def test_argv_home_and_home_ancestor_refuse(
    delegate_cmd: Callable[..., list[str] | int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(_write_config(tmp_path / "ro")))
    parent = _git_repo(tmp_path / "users")
    home = _git_repo(parent / "user")
    monkeypatch.setenv("HOME", str(home))
    link = tmp_path / "shortcut"
    link.symlink_to(home, target_is_directory=True)
    engine = _engine()
    assert delegate_cmd(cwd=str(home)) == engine.EX_USAGE
    assert delegate_cmd(cwd=str(parent)) == engine.EX_USAGE
    assert delegate_cmd(cwd=str(link)) == engine.EX_USAGE


def test_argv_missing_codex_binary_reports_its_own_code(
    delegate_cmd: Callable[..., list[str] | int],
    codex_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_launch.shutil, "which", lambda _name: None)
    assert delegate_cmd(cwd=str(_git_repo(tmp_path / "repo"))) == _engine().EX_NO_CODEX


def test_successful_run_is_journalled_for_resume(
    delegate_cmd: Callable[..., list[str] | int],
    codex_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `### SESSION` id codex prints is what a later --resume is validated against."""
    import command_center.codex_in_claude as cic

    uuid = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    repo = _git_repo(tmp_path / "repo")

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", f"session id: {uuid}\n")

    # Replaces the fixture's capturing stub, so the run is exercised for its side effect
    # (the journal write) rather than for the argv it returns.
    monkeypatch.setattr(cic, "_exec_codex", fake_run)
    with pytest.raises(KeyError):  # nothing captured — this stub does not record argv
        delegate_cmd(cwd=str(repo))
    records = codex_launch.read_journal()
    assert [r.session_id for r in records] == [uuid]
    assert records[0].resolved_cwd == str(repo.resolve()) and records[0].write is False
    assert codex_launch.resolve_resume_any(uuid)[0].session_id == uuid
