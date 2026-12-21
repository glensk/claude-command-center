#!/usr/bin/env python3
"""One process-table read started early, handed to the first display read (tp#3541).

``ccc ls`` needs the ``ps`` process table (background-task detection of the live rows) only
deep inside the reconcile pass, after ~0.5 s of imports and table reads, and then waits on
the ``ps`` child for 0.3-0.5 s. :func:`start` runs that SAME read in a daemon thread at the
very beginning (the lean entry point calls it for ``ls``), so the wait overlaps the rest of
the work; ``adapters.claude._read_ps_children`` asks :func:`take` before running its own.

A display read only: a veto read (``veto_ps_reads``) never takes it — it keeps its own
timeout and retry. A result older than :data:`MAX_AGE_S` (the process-tree cache window) or
a failed read is discarded and the caller reads afresh, so the prefetch can only ever save a
read, never answer differently from one. Stdlib-only and cheap to import.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

import subprocess
import threading
import time
from typing import Any

#: The ``ps`` invocation the process tree is built from (``adapters.claude``).
PS_ARGV = ("ps", "-Ao", "pid=,ppid=,command=")
#: A display read gives ``ps`` this long, no retry (``adapters.claude``).
DISPLAY_TIMEOUT_S = 5.0
#: A prefetch started longer ago than this is too old to stand in for a fresh read.
MAX_AGE_S = 3.0

_lock = threading.Lock()
_pending: dict[str, Any] = {}


def start() -> None:
    """Start the ``ps`` read in a daemon thread; a no-op while one is pending."""
    with _lock:
        if _pending:
            return
        box: dict[str, subprocess.CompletedProcess[str] | None] = {}

        def run() -> None:
            try:
                box["result"] = subprocess.run(
                    list(PS_ARGV),
                    capture_output=True,
                    text=True,
                    timeout=DISPLAY_TIMEOUT_S,
                    check=False,
                )
            except (subprocess.SubprocessError, OSError):
                box["result"] = None

        thread = threading.Thread(target=run, name="ccc-ps-prefetch", daemon=True)
        _pending.update(thread=thread, box=box, started=time.monotonic())
        thread.start()


def take() -> subprocess.CompletedProcess[str] | None:
    """The prefetched read (waiting for it to finish), once; ``None`` when none is pending,
    it is older than :data:`MAX_AGE_S`, or it failed — the caller then reads itself."""
    with _lock:
        pending = dict(_pending)
        _pending.clear()
    if not pending or time.monotonic() - pending["started"] > MAX_AGE_S:
        return None
    pending["thread"].join(DISPLAY_TIMEOUT_S + 1.0)
    result: subprocess.CompletedProcess[str] | None = pending["box"].get("result")
    if result is None or result.returncode != 0:
        return None
    return result
