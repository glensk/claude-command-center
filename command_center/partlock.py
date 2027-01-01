#!/usr/bin/env python3
"""One lock per recurring part of ccc, so that a part never runs twice at once.

Four parts run on a timer and by hand: the housekeeper (``ccc daemon``), the ``ccc await``
pass, the restart window (``ccc update-window``) and the free-tier test (``ccc quota -P``).
Each has one file ``app_home()/<name>.lock``, taken with ``flock`` inside the function that
does the pass, so every caller meets it. Any other program that does one of these parts
takes the same file the same way.

Nobody waits: a lock that is held means that the second run does nothing, says so and ends
with exit 0. The kernel drops the lock when its holder ends, also after a kill, so a lock
file that lies around means nothing and is never deleted. Child processes do not inherit
the lock.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import config

HOUSEKEEPER = "housekeeper"
AWAIT = "await"
RESTART_WINDOW = "restart-window"
QUOTA_TEST = "quota-test"


def path(name: str) -> Path:
    """The lock file of the part *name*."""
    return config.app_home() / f"{name}.lock"


def busy_note(name: str) -> str:
    """What a run says that found the lock of *name* held."""
    return f"another run holds {name}.lock, nothing done"


@contextmanager
def hold(name: str) -> Iterator[bool]:
    """Hold the lock of *name* for the block; yields ``False`` at once when it is held.

    Only a held lock is ``False``: a lock file that cannot be opened raises ``OSError``.
    """
    lock = path(name)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            held = False
        yield held
    finally:
        os.close(fd)  # releases the flock
