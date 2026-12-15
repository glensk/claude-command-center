"""``foreground.ForegroundChild`` (``continue-session start -T``): the fd and signal switch.

The child here is a tiny Python process, never ``ccc`` or ``claude``."""

from __future__ import annotations

import os
import pty
import signal
import subprocess
import sys
import termios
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


def _python(code: str) -> subprocess.Popen[bytes]:
    """A tiny Python child running *code* (stands in for ``ccc start-job``)."""
    return subprocess.Popen([sys.executable, "-c", code])  # noqa: S603


def test_finish_restores_the_modes_a_killed_child_left_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child puts its terminal (a pty on fd 0) in raw mode and is SIGKILLed: ``finish``
    puts back the modes saved before the spawn."""
    master, slave = pty.openpty()
    stdin = os.dup(0)
    try:
        os.dup2(slave, 0)
        before = termios.tcgetattr(slave)
        code = "import os, signal, tty\ntty.setraw(0)\nos.kill(os.getpid(), signal.SIGKILL)\n"
        monkeypatch.setattr(foreground, "_popen", lambda _argv: _python(code))
        monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: False)
        here = foreground.ForegroundChild()
        assert here.launch("job-1") == foreground.LAUNCHER_THIS_TERMINAL
        assert here.proc is not None
        assert here.proc.wait() == -signal.SIGKILL
        assert not here.alive()
        raw = termios.tcgetattr(slave)
        assert raw[3] & termios.ICANON == 0  # the dead child left it raw
        assert here.finish() == -signal.SIGKILL
        after = termios.tcgetattr(slave)
        # PENDIN: the kernel's own "re-read pending input" flag when ICANON comes back on
        after[3] &= ~getattr(termios, "PENDIN", 0)
        assert after == before
    finally:
        os.dup2(stdin, 0)
        for fd in (stdin, slave, master):
            os.close(fd)


def test_restore_tty_tolerates_no_state_and_a_vanished_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreground.restore_tty(None)
    master, slave = pty.openpty()
    saved = (slave, termios.tcgetattr(slave))
    os.close(slave)
    os.close(master)
    foreground.restore_tty(saved)  # closed fd: not a tty any more, no error

    def _fail(*_a: object) -> None:
        raise termios.error(5, "Input/output error")

    monkeypatch.setattr(foreground.os, "isatty", lambda _fd: True)
    monkeypatch.setattr(foreground.termios, "tcsetattr", _fail)
    foreground.restore_tty((0, saved[1]))  # a termios error is swallowed


def _same_file(fd: int, stat: os.stat_result) -> bool:
    now = os.fstat(fd)
    return (now.st_dev, now.st_ino) == (stat.st_dev, stat.st_ino)


def test_a_failed_redirect_restores_the_fds_and_still_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """``dup2`` fails half-way (fd 0 already on /dev/null): fds 0/1/2 are put back, a
    warning says so, the launch stands and ``finish`` still waits for the child."""
    marker = tmp_path / "waited"
    code = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
    monkeypatch.setattr(foreground, "_popen", lambda _argv: _python(code))
    monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: False)
    stats = [os.fstat(fd) for fd in (0, 1, 2)]
    real_dup2 = os.dup2
    failed: list[int] = []

    def _dup2(src: int, dst: int) -> int:
        if dst == 1 and not failed:
            failed.append(dst)
            raise OSError(9, "Bad file descriptor")
        return real_dup2(src, dst)

    monkeypatch.setattr(foreground.os, "dup2", _dup2)
    before = signal.getsignal(signal.SIGINT)
    here = foreground.ForegroundChild()
    assert here.launch("job-1") == foreground.LAUNCHER_THIS_TERMINAL
    assert failed == [1]
    assert all(_same_file(fd, stat) for fd, stat in zip((0, 1, 2), stats, strict=True))
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN  # Ctrl-C still the session's
    assert here.finish() == 0
    assert marker.exists()
    assert signal.getsignal(signal.SIGINT) == before
    assert not Path(here.log_path).exists()
    assert "cannot quiet this terminal" in capfd.readouterr().err


def test_a_failed_restore_still_closes_every_saved_dup(monkeypatch: pytest.MonkeyPatch) -> None:
    """``dup2`` fails on fd 1 while putting the fds back: the error propagates, yet all
    three saved dups are closed (none leaks) and the list is emptied."""
    here = foreground.ForegroundChild()
    here._saved = [os.dup(fd) for fd in (0, 1, 2)]  # pylint: disable=protected-access
    saved = list(here._saved)  # pylint: disable=protected-access
    real_dup2 = os.dup2
    failed: list[int] = []

    def _dup2(src: int, dst: int) -> int:
        if dst == 1 and not failed:  # once: pytest's own capture dup2s fd 1 too
            failed.append(dst)
            raise OSError(9, "Bad file descriptor")
        return real_dup2(src, dst)

    monkeypatch.setattr(foreground.os, "dup2", _dup2)
    with pytest.raises(OSError, match="Bad file descriptor"):
        here._restore_fds()  # pylint: disable=protected-access
    assert failed == [1]
    assert here._saved == []  # pylint: disable=protected-access
    for dup in saved:
        with pytest.raises(OSError):
            os.fstat(dup)


def test_a_failed_log_file_keeps_the_fds(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def _mkstemp(**_k: object) -> tuple[int, str]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(foreground, "_popen", lambda _argv: _python(""))
    monkeypatch.setattr(automated, "refuse_start", lambda *_a, **_k: False)
    monkeypatch.setattr(foreground.tempfile, "mkstemp", _mkstemp)
    stats = [os.fstat(fd) for fd in (0, 1, 2)]
    here = foreground.ForegroundChild()
    assert here.launch("job-1") == foreground.LAUNCHER_THIS_TERMINAL
    assert all(_same_file(fd, stat) for fd, stat in zip((0, 1, 2), stats, strict=True))
    assert here.finish() == 0
    assert "No space left on device" in capfd.readouterr().err
