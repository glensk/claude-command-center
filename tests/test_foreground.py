"""``foreground.ForegroundChild`` (``continue-session start -T``): the fd and signal switch.

The child here is a tiny Python process, never ``ccc`` or ``claude``."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from command_center import automated, foreground


def test_child_keeps_the_terminal_while_the_parent_is_quiet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The child inherits the ORIGINAL fd 1; the parent's own output while it runs goes to
    the log and is replayed after ``finish``; fds and SIGINT are restored."""
    seen: dict[str, list[str]] = {}
    marker = tmp_path / "go"

    def _popen(argv: list[str]) -> subprocess.Popen[bytes]:
        seen["argv"] = argv
        code = (
            "import os, sys, time\n"
            f"while not os.path.exists({str(marker)!r}): time.sleep(0.01)\n"
            "print('child on the terminal')\n"
        )
        return subprocess.Popen([sys.executable, "-c", code])  # noqa: S603

    monkeypatch.setattr(foreground, "_popen", _popen)
    monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: False)
    before = signal.getsignal(signal.SIGINT)
    here = foreground.ForegroundChild()
    assert here.launch("job-1", timeout=3.0) == foreground.LAUNCHER_THIS_TERMINAL
    assert seen["argv"] == ["ccc", "start-job", "--no-grant", "job-1"]
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    os.write(1, b"parent while quiet\n")  # fd 1 itself: capfd's sys.stdout bypasses it
    assert os.read(0, 1) == b""  # stdin is /dev/null: nothing steals the keyboard
    marker.write_text("", encoding="utf-8")
    assert here.finish() == 0
    assert signal.getsignal(signal.SIGINT) == before
    assert not Path(here.log_path).exists()
    out = capfd.readouterr().out
    assert "child on the terminal" in out
    assert out.index("child on the terminal") < out.index("parent while quiet")  # replayed


def test_finish_without_a_child_is_a_no_op() -> None:
    assert foreground.ForegroundChild().finish() is None


def test_launch_refused_under_automation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: True)
    monkeypatch.setattr(foreground, "_popen", lambda _argv: pytest.fail("must not spawn"))
    here = foreground.ForegroundChild()
    assert here.launch("job-1") == ""
    assert here.finish() is None


def test_launch_reports_a_missing_ccc(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _popen(_argv: list[str]) -> subprocess.Popen[bytes]:
        raise FileNotFoundError("ccc")

    monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: False)
    monkeypatch.setattr(foreground, "_popen", _popen)
    assert foreground.ForegroundChild().launch("job-1") == ""
    assert "cannot run ccc start-job" in capsys.readouterr().err


def test_terminal_ok_is_false_on_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(foreground.os, "isatty", lambda _fd: False)
    assert not foreground.terminal_ok()
    monkeypatch.setattr(foreground.os, "isatty", lambda _fd: True)
    assert foreground.terminal_ok()
