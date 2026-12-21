"""The ``launcher = "term-open"`` rung and the terminal registry (tp#3467 B6) — no real
launcher, no real terminal: ``subprocess.run`` is faked throughout."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from command_center import config, terminal, termopen

_RID = "rid-1"
# The real ancestry walk, captured before the autouse conftest fixture blanks it.
_REAL_GUI_APP = terminal.gui_app_in_ancestry


def _reply(outcome: str, **extra: Any) -> str:
    doc = {
        "version": 1,
        "verb": "open",
        "terminal": "ghostty",
        "outcome": outcome,
        "tty": "/dev/ttys007",
        "term_id": "T-9",
        "request_id": _RID,
        "detail": "",
        **extra,
    }
    return json.dumps(doc) + "\n"


@pytest.mark.parametrize(
    ("rc", "stdout", "outcome", "backend"),
    [
        (0, _reply("created"), termopen.CREATED, "ghostty"),
        (0, _reply("created", terminal="iterm2"), termopen.CREATED, "iterm"),
        (0, _reply("created", terminal="terminal"), termopen.CREATED, "terminal"),
        (0, _reply("created", request_id="someone-else"), termopen.UNCERTAIN, "ghostty"),
        (3, _reply("refused"), termopen.REFUSED, "ghostty"),
        (4, _reply("uncertain"), termopen.UNCERTAIN, "ghostty"),
        (5, _reply("partial"), termopen.UNCERTAIN, "ghostty"),
        (2, json.dumps({"version": 1, "outcome": "error", "detail": "bad"}), "refused", ""),
        (3, "", termopen.REFUSED, ""),
        (2, "usage: term-open …", termopen.REFUSED, ""),
        (0, "", termopen.UNCERTAIN, ""),
        (4, "", termopen.UNCERTAIN, ""),
        (1, "Traceback …", termopen.UNCERTAIN, ""),
    ],
)
def test_classify_refuses_only_on_evidence(
    rc: int, stdout: str, outcome: str, backend: str
) -> None:
    """Only a stated refusal (or exit 2/3) may move the ladder on; a reply that is not a
    created tab for OUR request id is uncertain, never a refusal."""
    got = termopen.classify(rc, stdout, "", _RID)
    assert (got.outcome, got.backend, got.request_id) == (outcome, backend, _RID)


class _Run:
    """A fake ``subprocess.run``: records argv + env, answers *result* or raises it."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        if isinstance(self.result, BaseException):
            raise self.result
        rc, out = self.result
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")


def _on_path(name: str) -> str:
    return f"/opt/bin/{name}"


@pytest.fixture(name="launcher_on_path")
def _launcher_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(termopen.shutil, "which", _on_path)


@pytest.mark.usefixtures("launcher_on_path")
def test_open_tab_argv_and_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _Run((0, _reply("created")))
    monkeypatch.setattr(termopen.subprocess, "run", run)
    got = termopen.open_tab(
        "ccc start-job 'x y'",
        timeout=12,
        cwd="/repo",
        env=("CCC_HOME=/h", "PATH=/p"),
        cmd="term-open --quiet",
        request_id=_RID,
    )
    assert got == termopen.OpenResult(
        termopen.CREATED, backend="ghostty", tty="/dev/ttys007", term_id="T-9", request_id=_RID
    )
    argv, kwargs = run.calls[0]
    assert argv == [
        "/opt/bin/term-open",
        "--quiet",
        "open",
        "-j",
        "-r",
        _RID,
        "-d",
        "/repo",
        "-e",
        "CCC_HOME=/h",
        "-e",
        "PATH=/p",
        "-c",
        "ccc start-job 'x y'",
    ]
    assert kwargs["env"][termopen.TIMEOUT_ENV] == "12"
    assert kwargs["timeout"] == 12 + termopen.GRACE_S


@pytest.mark.parametrize(
    ("result", "which", "outcome"),
    [
        (subprocess.TimeoutExpired(["term-open"], 1), "/opt/bin/term-open", termopen.UNCERTAIN),
        (PermissionError("denied"), "/opt/bin/term-open", termopen.REFUSED),
        ((0, _reply("created")), None, termopen.REFUSED),  # not on PATH: never run
    ],
)
def test_open_tab_failures(
    monkeypatch: pytest.MonkeyPatch, result: Any, which: str | None, outcome: str
) -> None:
    run = _Run(result)
    monkeypatch.setattr(termopen.subprocess, "run", run)
    monkeypatch.setattr(termopen.shutil, "which", lambda _name: which)
    assert termopen.open_tab("x", timeout=5, cmd="term-open").outcome == outcome
    assert len(run.calls) == (0 if which is None else 1)


def test_pre_begin_timeout_refusal_reads_refused() -> None:
    """The launcher's timeout before acting (exit 3, ``not_sent``) is a refusal: safe to
    re-run, never ``uncertain``."""
    out = json.dumps({"version": 1, "verb": "input", "outcome": "refused", "not_sent": True})
    assert termopen.classify_drive(3, out + "\n", "").outcome == termopen.REFUSED


@pytest.mark.parametrize(
    ("env", "bound"),
    [(None, 45.0), ("20", 35.0), ("0.5", 15.5), ("120", 75.0), ("-1", 45.0), ("x", 45.0)],
)
@pytest.mark.usefixtures("launcher_on_path")
def test_input_waits_for_the_launchers_drive_bound(
    monkeypatch: pytest.MonkeyPatch, env: str | None, bound: float
) -> None:
    """``input`` waits the launcher's ``TERM_OPEN_DRIVE_TIMEOUT_S`` bound (default 30 s,
    cap 60 s) plus 15 s, ``keys`` that plus its waits and delays; ``close`` keeps 20 s."""
    if env is None:
        monkeypatch.delenv(termopen.DRIVE_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(termopen.DRIVE_TIMEOUT_ENV, env)
    run = _Run((0, json.dumps({"outcome": "delivered"})))
    monkeypatch.setattr(termopen.subprocess, "run", run)
    termopen.send_input("/dev/ttys007", "ghostty", "hi", cmd="term-open")
    termopen.send_keys("/dev/ttys007", "ghostty", ["wait:2", "enter"], delay=0.5, cmd="term-open")
    termopen.close_tab("/dev/ttys007", "ghostty", cmd="term-open")
    timeouts = [kwargs["timeout"] for _argv, kwargs in run.calls]
    assert timeouts == [bound, bound + 3.0, 20.0]


def _fixed_uuid() -> Any:
    return SimpleNamespace(hex=_RID)


@pytest.fixture(name="term_open_cfg")
def _term_open_cfg(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``launcher = "term-open"`` (its command on PATH); every tmux window is recorded."""
    monkeypatch.setattr(termopen.shutil, "which", _on_path)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="term-open"))
    tmux: list[str] = []

    def window(command: str, cwd: str | None = None) -> terminal.TmuxLanding:
        del cwd
        tmux.append(command)
        return terminal.TmuxLanding("ccc", "ccc:1", "%1")

    monkeypatch.setattr(terminal, "_tmux_window", window)
    return tmux


@pytest.mark.parametrize(
    ("rc", "stdout", "tab_only", "launcher", "uncertain", "tmux_windows"),
    [
        (0, _reply("created"), False, "term-open", False, 0),
        (4, _reply("uncertain"), False, "term-open", True, 0),  # never a second launch
        (3, _reply("refused", detail="Automation denied (-1743)"), False, "tmux", False, 1),
        (3, _reply("refused", detail="Automation denied (-1743)"), True, "", False, 0),
    ],
)
def test_start_job_launch_through_term_open(  # pylint: disable=too-many-positional-arguments
    monkeypatch: pytest.MonkeyPatch,
    term_open_cfg: list[str],
    rc: int,
    stdout: str,
    tab_only: bool,
    launcher: str,
    uncertain: bool,
    tmux_windows: int,
) -> None:
    run = _Run((rc, stdout))
    monkeypatch.setattr(termopen.subprocess, "run", run)
    monkeypatch.setattr(termopen.uuid, "uuid4", _fixed_uuid)
    got = terminal.start_job_launch("sid-1", tab_only=tab_only)
    assert got == launcher
    assert terminal.launch_uncertain(got) is uncertain
    assert len(term_open_cfg) == tmux_windows
    argv = run.calls[0][0]
    assert argv[-2:] == ["-c", "ccc start-job sid-1"]
    assert argv[argv.index("-r") + 1] == _RID
    contract = terminal.launch_contract(got)
    if launcher == "term-open":
        assert contract == {
            "launcher": "term-open",
            "backend": "ghostty",
            "outcome": "uncertain" if uncertain else "created",
            "request_id": _RID,
        }
        assert ("probably" in terminal.describe_launcher(got)) is uncertain
    elif not launcher:
        assert contract["outcome"] == "refused"
        assert "-1743" in terminal.launch_reason(got)


@pytest.mark.parametrize(
    ("on_path", "allow_tmux", "expected"),
    [
        (True, False, terminal.Backend("term-open")),
        (False, False, terminal.Backend("term-open", False, terminal.REASON_NO_TERM_OPEN)),
        (False, True, terminal.Backend("tmux", reason=terminal.REASON_NO_TERM_OPEN)),
    ],
)
def test_resolve_backend_term_open(
    monkeypatch: pytest.MonkeyPatch, on_path: bool, allow_tmux: bool, expected: Any
) -> None:
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="term-open"))
    monkeypatch.setattr(termopen.shutil, "which", lambda n: f"/opt/bin/{n}" if on_path else None)
    assert terminal.resolve_backend(allow_tmux=allow_tmux) == expected


def _probe_reply(terminal_name: str, outcome: str = "ok") -> str:
    return json.dumps(
        {"version": 1, "verb": "probe", "terminal": terminal_name, "outcome": outcome}
    )


@pytest.mark.parametrize(
    ("result", "gui"),
    [
        ((0, _probe_reply("ghostty")), "ghostty"),
        ((0, _probe_reply("iterm2")), "iterm"),
        ((0, _probe_reply("terminal")), "term-open"),
        ((3, _probe_reply("ghostty", "refused")), "term-open"),
        ((0, "not json"), "term-open"),
        (subprocess.TimeoutExpired(["term-open"], 1), "term-open"),
    ],
)
@pytest.mark.usefixtures("launcher_on_path")
def test_gui_backend_under_term_open_follows_its_probe(
    monkeypatch: pytest.MonkeyPatch, result: Any, gui: str
) -> None:
    """tp#3467 B8d: ``launcher = "term-open"`` takes the GUI backend from ``probe -j`` (one
    run per TTL), and a probe that names no Ghostty / iTerm2 is never read as iTerm."""
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="term-open"))
    monkeypatch.setattr(terminal, "_TERM_OPEN_PROBE_CACHE", {})
    run = _Run(result)
    monkeypatch.setattr(termopen.subprocess, "run", run)
    assert terminal.gui_backend() == gui
    assert terminal.gui_backend() == gui
    assert [argv for argv, _kw in run.calls] == [["/opt/bin/term-open", "probe", "-j"]]


def _psrow(ppid: int, tty: str, command: str) -> Any:
    from command_center.snapshot import PsRow

    return PsRow(ppid, tty, "S", command)


@pytest.mark.parametrize(
    ("host_command", "expected"),
    [
        ("/Applications/Ghostty.app/Contents/MacOS/ghostty", "ghostty"),
        ("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal", "terminal"),
        ("/opt/homebrew/bin/tmux new-session -d -s ccc", "tmux"),
        ("/usr/libexec/sshd-session", ""),
    ],
)
def test_hosting_backend(monkeypatch: pytest.MonkeyPatch, host_command: str, expected: str) -> None:
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _REAL_GUI_APP)
    table = {
        42: _psrow(41, "ttys004", "claude --session-id x"),
        41: _psrow(40, "ttys004", "-zsh"),
        40: _psrow(1, "??", host_command),
    }
    assert terminal.hosting_backend(42, table) == expected
