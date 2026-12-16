#!/usr/bin/env python3
"""Run a successor's ``ccc start-job`` in THIS terminal (``continue-session start -T``).

The relay's launch ladder (iTerm2 tab, then tmux) opens the successor somewhere else. A person
who runs the relay from an interactive shell wants it right here, in the foreground. The
invoking process cannot both BE the successor and wait for its accept, so
:class:`ForegroundChild` starts ``ccc start-job --no-grant <id>`` as a CHILD that inherits this
terminal (stdin, stdout, stderr and the foreground process group; ``start-job`` then execs
``claude`` in place, with its own account pin) and the caller keeps driving the transfer
(accept wait, finalize) quietly: from the launch on, this process's fds 0/1/2 point at
``/dev/null`` and a private log file, so nothing it or a subprocess it spawns prints lands on
the session's screen and nothing it runs reads the keyboard. SIGINT and SIGQUIT are ignored
here while the child runs (a Ctrl-C belongs to the session). :meth:`ForegroundChild.finish`
waits for the child, restores the fds, signal handlers and the terminal's modes (saved before
the spawn: a successor killed or crashed in raw mode would leave the terminal raw) and replays
the log.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import termios
from typing import Any

#: The transfer's ``launcher`` when its successor runs in the invoking terminal. Not a rung of
#: ``terminal.LAUNCHERS``: no tab and no tmux window was opened.
LAUNCHER_THIS_TERMINAL = "this_terminal"

_QUIET_SIGNALS = (signal.SIGINT, signal.SIGQUIT)


def terminal_ok() -> bool:
    """True when fds 0 AND 1 are terminals: the child inherits exactly those, and the
    successor needs both to run interactive."""
    return os.isatty(0) and os.isatty(1)


def _popen(argv: list[str]) -> subprocess.Popen[bytes]:
    """The child, with this process's stdio, environment and process group (a seam)."""
    return subprocess.Popen(argv)  # noqa: S603 - fixed argv, no shell


def save_tty() -> tuple[int, list[Any]] | None:
    """``(fd, termios attributes)`` of the first of fds 0/1/2 that is a terminal, ``None``
    without one (or when it cannot be read): what :func:`restore_tty` puts back."""
    for fd in (0, 1, 2):
        if os.isatty(fd):
            try:
                return fd, termios.tcgetattr(fd)
            except termios.error:
                return None
    return None


def restore_tty(saved: tuple[int, list[Any]] | None) -> None:
    """Put back the modes :func:`save_tty` read (a child killed or crashed in raw mode
    leaves the terminal raw); a no-op without them or when the fd is no terminal now."""
    if saved is None:
        return
    fd, attrs = saved
    try:
        if os.isatty(fd):
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
    except termios.error:
        pass


class ForegroundChild:
    """At most one ``ccc start-job --no-grant <id>`` child in this terminal, per run."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = ""
        self._saved: list[int] = []
        self._handlers: dict[int, Any] = {}
        self._tty: tuple[int, list[Any]] | None = None

    def launch(self, session_id: str, *, timeout: float = 0.0) -> str:
        """The relay opener: start the child; :data:`LAUNCHER_THIS_TERMINAL` or ``""``.

        Same signature as ``continue_session._launch`` (*timeout* is unused: nothing is
        scripted). ``""`` when a child already ran in this run (a terminal holds one
        successor), when ``AI_AUTOMATED`` enforce refuses the start, or ``ccc`` cannot run.
        The terminal's modes are saved before the spawn (:meth:`finish` restores them)."""
        del timeout
        from . import automated

        if self.proc is not None:
            print("error: this terminal already ran a successor in this run", file=sys.stderr)
            return ""
        if automated.refuse_start(session_id, "start_job_this_terminal"):
            return ""
        sys.stdout.flush()
        sys.stderr.flush()
        self._tty = save_tty()
        try:
            self.proc = _popen(["ccc", "start-job", "--no-grant", session_id])
        except OSError as exc:
            self._tty = None
            print(f"error: cannot run ccc start-job: {exc}", file=sys.stderr)
            return ""
        self._quiet()
        return LAUNCHER_THIS_TERMINAL

    def alive(self) -> bool:
        """True while the child runs (the ``-T`` accept wait has no deadline meanwhile)."""
        return self.proc is not None and self.proc.poll() is None

    def _quiet(self) -> None:
        """Point fds 0/1/2 at /dev/null and the log; ignore SIGINT/SIGQUIT (after the spawn,
        so the child keeps the default dispositions). A redirect that fails half-way puts
        the fds back and says so; the child still runs and :meth:`finish` waits for it."""
        try:
            self._redirect()
        except OSError as exc:
            self._restore_fds()
            print(
                f"warning: cannot quiet this terminal ({exc}); the relay's output may show "
                "in the session",
                file=sys.stderr,
            )
        for sig in _QUIET_SIGNALS:
            self._handlers[sig] = signal.signal(sig, signal.SIG_IGN)

    def _redirect(self) -> None:
        fd, self.log_path = tempfile.mkstemp(prefix="ccc-this-terminal-", suffix=".log")
        try:
            for target in (0, 1, 2):
                self._saved.append(os.dup(target))
            null = os.open(os.devnull, os.O_RDONLY)
            try:
                os.dup2(null, 0)
            finally:
                os.close(null)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
        finally:
            os.close(fd)

    def finish(self) -> int | None:
        """Wait for the child, restore this terminal (fds, signal handlers, modes) and
        replay the log; the child's exit status, ``None`` when no child was started."""
        if self.proc is None:
            return None
        try:
            code = self.proc.wait()
        finally:
            self._restore()
        return code

    def _restore_fds(self) -> None:
        """Put the saved fds 0/1/2 back; every saved dup is closed even when a ``dup2``
        fails half-way (that error still propagates)."""
        sys.stdout.flush()
        sys.stderr.flush()
        saved, self._saved = self._saved, []
        try:
            for fd, dup in enumerate(saved):
                os.dup2(dup, fd)
        finally:
            for dup in saved:
                with contextlib.suppress(OSError):
                    os.close(dup)

    def _restore(self) -> None:
        try:
            self._restore_fds()
            for sig, handler in self._handlers.items():
                signal.signal(sig, handler)
            self._handlers = {}
        finally:
            restore_tty(self._tty)
            self._tty = None
        if not self.log_path:
            return
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as handle:
                logged = handle.read()
            os.unlink(self.log_path)
        except OSError:
            logged = ""
        if logged:
            sys.stdout.write(logged)
            sys.stdout.flush()
