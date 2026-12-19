"""Codex ``/switch``: process discovery, argv/env and launch records."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from codexswitchstub import THREAD, _mk, _record, _table

from command_center import codex_switch as cs
from command_center.snapshot import PsRow

pytestmark = pytest.mark.usefixtures("_records_under_tmp")


# --------------------------------------------------------------------------- #
# process discovery + argv/env
# --------------------------------------------------------------------------- #


def test_find_codex_pid_walks_to_the_outermost_exact_program() -> None:
    table = _table()
    assert cs.find_codex_pid(500, table) == 300
    assert cs.find_codex_pid(350, table) == 300  # the helper is not codex
    assert cs.find_codex_pid(200, table) == 0  # tp mentions codex, is not codex
    table[600] = PsRow(ppid=300, tty="ttys006", stat="S", command="codex app-server")
    assert cs.find_codex_pid(600, table) == 300  # a codex under codex → the outer one
    assert cs.find_codex_pid(999, table) == 0
    # the TUI itself is no app-server: the old layout never takes the daemon detour
    assert not cs.is_app_server(table[300].command) and cs.is_app_server(table[600].command)
    assert not cs.is_app_server("/x/bin/codex-code-mode-host app-server")


def test_shell_pid_of_finds_the_tab_shell() -> None:
    assert cs.shell_pid_of(300, _table()) == 100
    assert cs.shell_pid_of(100, _table()) == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is a macOS sysctl")
def test_procargs_reads_this_very_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCC_SWITCH_PROBE", "yes")
    exe, argv, env = cs.procargs(os.getpid())
    assert "python" in exe.lower() and argv
    # setenv after exec is invisible to the kernel buffer — that is exactly why
    # env_carry does not diff against the SHELL's buffer.
    assert env.get("CCC_SWITCH_PROBE") is None
    assert "PATH" in env
    with pytest.raises(OSError):
        cs.procargs(0)


def test_relaunch_options_keeps_the_allow_list_in_every_spelling() -> None:
    argv = [
        "codex",
        "--ask-for-approval",
        "never",
        "-C",
        "/repo",
        "-c",
        'default_permissions="hardened-review"',
        "-mgpt-5.6-sol",
        "--model=gpt-5.6-sol",
        "-anever",
        "-cfoo=bar",
        "--search",
        "-i",
        "/tmp/shot.png",
        "--image=/tmp/other.png",
        "Review of tp#210 with spaces\nand a newline",
    ]
    assert cs.relaunch_options(argv) == [
        "--ask-for-approval",
        "never",
        "-C",
        "/repo",
        "-c",
        'default_permissions="hardened-review"',
        "-mgpt-5.6-sol",
        "--model=gpt-5.6-sol",
        "-anever",
        "-cfoo=bar",
        "--search",
    ]


def test_relaunch_options_keeps_options_after_resume_and_drops_its_selectors() -> None:
    argv = ["codex", "-m", "x", "resume", "--last", "--all", "-c", "a=b", "-C", "/w", "old-id"]
    assert cs.relaunch_options(argv) == ["-m", "x", "-c", "a=b", "-C", "/w"]
    # pylint: disable=use-implicit-booleaness-not-comparison
    assert cs.relaunch_options(["codex", "resume", THREAD, "--include-non-interactive"]) == []
    assert cs.relaunch_options(["codex"]) == []


@pytest.mark.parametrize(
    ("argv", "match"),
    [
        (["codex", "exec", "--json", "do it"], "not an interactive TUI"),
        (["codex", "-m", "x", "review"], "not an interactive TUI"),
        (["codex", "--frobnicate", "p"], "unknown codex option --frobnicate"),
        (["codex", "-z", "p"], "unknown codex option -z"),
        (["codex", "--remote", "ws://h:1", "p"], "remote app-server"),
        (["codex", "resume", "--remote-auth-token-env=T", THREAD], "remote app-server"),
        (["codex", "-m"], "has no value"),
    ],
)
def test_relaunch_options_refuses(argv: list[str], match: str) -> None:
    with pytest.raises(cs.SwitchError, match=match):
        cs.relaunch_options(argv)


def test_option_value_takes_the_last_spelling() -> None:
    names = frozenset({"-p", "--profile"})
    assert cs.option_value(["-p", "one", "--profile=two", "-pthree"], names) == "three"
    assert cs.option_value(["-m", "x"], names) == ""


def test_env_carry_keeps_launcher_families_only() -> None:
    codex_env = {
        "AI_PUSH_LOCAL_ONLY": "1",
        "TP_REVIEW_CODEX_EFFORT": "xhigh",
        "CODEX_HOME": "/Users/a/.codex",  # replaced, never carried
        "CODEX_SQLITE_HOME": "/elsewhere",  # storage routing — never
        "CODEX_IN_CLAUDE_IGNORE_QUOTA": "1",
        "CODEX_ACCESS_TOKEN": "x",  # secret-shaped
        "OPENAI_API_KEY": "sk-secret",  # not a family, and secret-shaped
        "CCC_INTERNAL": "1",  # never
        "HOMEBREW_PREFIX": "/opt/homebrew",  # a .zshrc export: not a launcher family
        "TP_SAME": "same",
        "TP_CTRL": "a\nb",  # control character
        "AI_LONG": "x" * 3000,
    }
    assert cs.env_carry(codex_env, {"TP_SAME": "same"}) == {
        "AI_PUSH_LOCAL_ONLY": "1",
        "CODEX_IN_CLAUDE_IGNORE_QUOTA": "1",
        "TP_REVIEW_CODEX_EFFORT": "xhigh",
    }


def test_profile_mismatch(tmp_path: Path) -> None:
    src, dst = _mk(tmp_path / "src"), _mk(tmp_path / "dst")
    assert cs.profile_mismatch(["-m", "x"], src, dst) == ""
    assert "no " in cs.profile_mismatch(["-p", "rev"], src, dst)
    (src / "rev.config.toml").write_text("a = 1\n", encoding="utf-8")
    (dst / "rev.config.toml").write_text("a = 2\n", encoding="utf-8")
    assert "differs" in cs.profile_mismatch(["--profile=rev"], src, dst)
    (dst / "rev.config.toml").write_text("a = 1\n", encoding="utf-8")
    assert cs.profile_mismatch(["-prev"], src, dst) == ""
    (dst / "rev.config.toml").unlink()
    (dst / "rev.config.toml").symlink_to(src / "rev.config.toml")
    assert cs.profile_mismatch(["-p", "rev"], src, dst) == ""


# --------------------------------------------------------------------------- #
# launch records, markers, trampoline
# --------------------------------------------------------------------------- #


def test_record_round_trip_is_private_and_pruned(tmp_path: Path) -> None:
    record = _record(tmp_path)
    stale = cs.record_dir() / "deadbeefdeadbeef.json"
    stale.write_text("{}", encoding="utf-8")
    os.utime(stale, (1, 1))
    path = cs.write_record(record)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert cs.read_record(record.token) == record
    assert not stale.exists()
    with pytest.raises(cs.SwitchError, match="malformed launch token"):
        cs.read_record("../etc/passwd")
    with pytest.raises(cs.SwitchError, match="no usable launch record"):
        cs.read_record("feedfacefeedface")


def test_exec_argv_env_pins_the_seat_and_strips_routing_names(tmp_path: Path) -> None:
    record = _record(tmp_path)
    base = {"PATH": "/bin", "CODEX_HOME": "/stale", "CODEX_SQLITE_HOME": "/x", "TERM": "xterm"}
    argv, env = cs.exec_argv_env(record, base_env=base)
    assert argv == ["codex", *record.options, "resume", THREAD]
    assert env == {
        "PATH": "/bin",
        "TERM": "xterm",
        "AI_PUSH_LOCAL_ONLY": "1",
        "CODEX_HOME": str(tmp_path / ".codex-de"),
    }
    assert cs.exec_argv_env(record, source=True, base_env=base)[1]["CODEX_HOME"] == str(
        tmp_path / ".codex"
    )
    assert cs.exec_line(record.token) == "ccc codex-switch-exec 0123456789abcdef"
    assert cs.exec_line(record.token, source=True).endswith(" -S")


def test_pending_marker_expires() -> None:
    cs.mark_pending(THREAD, "0123456789abcdef")
    assert cs.pending_token(THREAD) == "0123456789abcdef"
    os.utime(cs.pending_path(THREAD), (1, 1))
    assert cs.pending_token(THREAD) == ""
    cs.clear_pending(THREAD)
    assert not cs.pending_path(THREAD).exists()
