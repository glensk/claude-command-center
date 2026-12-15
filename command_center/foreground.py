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
waits for the child, restores the fds and signal handlers and replays the log.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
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


class ForegroundChild:
    """At most one ``ccc start-job --no-grant <id>`` child in this terminal, per run."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = ""
        self._saved: list[int] = []
        self._handlers: dict[int, Any] = {}

    def launch(self, session_id: str, *, timeout: float = 0.0) -> str:
        """The relay opener: start the child; :data:`LAUNCHER_THIS_TERMINAL` or ``""``.

        Same signature as ``continue_session._launch`` (*timeout* is unused: nothing is
        scripted). ``""`` when a child already ran in this run (a terminal holds one
        successor), when ``AI_AUTOMATED`` enforce refuses the start, or ``ccc`` cannot run."""
        del timeout
        from . import automated

        if self.proc is not None:
            print("error: this terminal already ran a successor in this run", file=sys.stderr)
            return ""
        if automated.refuse_start(session_id, "start_job_this_terminal"):
            return ""
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            self.proc = _popen(["ccc", "start-job", "--no-grant", session_id])
        except OSError as exc:
            print(f"error: cannot run ccc start-job: {exc}", file=sys.stderr)
            return ""
        self._quiet()
        return LAUNCHER_THIS_TERMINAL

    def _quiet(self) -> None:
        """Point fds 0/1/2 at /dev/null and the log; ignore SIGINT/SIGQUIT (after the spawn,
        so the child keeps the default dispositions)."""
        fd, self.log_path = tempfile.mkstemp(prefix="ccc-this-terminal-", suffix=".log")
        self._saved = [os.dup(0), os.dup(1), os.dup(2)]
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
        for sig in _QUIET_SIGNALS:
            self._handlers[sig] = signal.signal(sig, signal.SIG_IGN)

    def finish(self) -> int | None:
        """Wait for the child, restore this terminal and replay the log; the child's exit
        status, ``None`` when no child was started."""
        if self.proc is None:
            return None
        try:
            code = self.proc.wait()
        finally:
            self._restore()
        return code

    def _restore(self) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, saved in enumerate(self._saved):
            os.dup2(saved, fd)
            os.close(saved)
        self._saved = []
        for sig, handler in self._handlers.items():
            signal.signal(sig, handler)
        self._handlers = {}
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
