#!/usr/bin/env python3
"""Show each answer of ``ccc quota`` to a second program, which compares. Off by default.

With ``quota_compare_program`` in config.toml (the full path of a program) :func:`after_answer`
starts ``PROGRAM quota -A`` once the answer is out, in a session of its own, and never waits for
it. Its input is one JSON object::

    {"version": 1, "now": SECOND, "words": ["-p", ID, "-j"], "out": STDOUT, "code": EXIT_CODE}

Only the plain forms are shown: ``-j``, ``-b``, ``-p ID`` and ``-p ID -j``. Whatever the program
does, the caller's answer and exit code are out of its reach: its output goes nowhere, and a
program that is missing or cannot be started is no error.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import atexit
import json
import os
import tempfile
from typing import TYPE_CHECKING

from . import config

if TYPE_CHECKING:
    import argparse

VERSION = 1


def after_answer(args: argparse.Namespace, now: int, out: str, code: int) -> None:
    """``ccc quota`` answers *args*, asked at *now*, with *out* and *code*: show it at the end."""
    try:
        program = os.path.expanduser(config.load_config().quota_compare_program)
        if not os.path.isabs(program) or args.model or args.refresh:
            return
        words = ["-p", args.provider] if args.provider else ["-b"] if args.best else []
        if args.json and not args.best:
            words.append("-j")
        if args.provider and args.best or not words:
            return
        said = {"version": VERSION, "now": now, "words": words, "out": out + "\n", "code": code}
        atexit.register(_show, program, json.dumps(said).encode())
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass  # never into the caller's answer or exit code


def _show(program: str, said: bytes) -> None:
    """Runs at exit, when the answer is out."""
    try:
        # a pipe would hold only so much and then wait for a reader
        with tempfile.TemporaryFile(buffering=0) as given:
            given.write(said)
            given.seek(0)
            # what the caller waits for to close must not live on in the other program
            for number in os.listdir("/dev/fd"):
                if int(number) > 2:
                    _keep_here(int(number))
            os.posix_spawn(
                program,
                [program, "quota", "-A"],
                {**os.environ, "CCC_NO_FORWARD": "1"},
                file_actions=[
                    (os.POSIX_SPAWN_DUP2, given.fileno(), 0),
                    (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                    (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
                ],
                setsid=True,
            )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


def _keep_here(number: int) -> None:
    try:
        os.set_inheritable(number, False)
    except OSError:
        pass  # the one that listed the others is closed already
