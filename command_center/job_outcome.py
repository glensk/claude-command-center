#!/usr/bin/env python3
"""Per-run outcome report for a job wrapper that sets ``JOB_OUTCOME_FILE``.

A scheduler wrapper may run a ccc job (``ccc daemon``, ``ccc sync-future``, ``ccc await
-r``, ``ccc update-window``, ``ccc quota -P``) with ``JOB_OUTCOME_FILE=<private file>`` in
its environment and read back ONE line ``<outcome> <summary>`` after the job exits. The
contract:

- ``outcome`` is one of :data:`OUTCOMES`: ``acted`` (the run changed something), ``noop``
  (it checked, nothing was due), ``skipped`` (a gate stopped it), ``error`` (it failed,
  even with exit 0);
- ``summary`` is concrete (counts, names), one line, cut at :data:`SUMMARY_MAX`
  characters; the file is OVERWRITTEN;
- without the variable (an operator run, a test) nothing is written.

:func:`report` never raises for an unset variable or a failed write: the outcome is a
diagnostic and must never change what the job does or its exit status.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import sys
from collections.abc import Mapping

OUTCOME_ENV = "JOB_OUTCOME_FILE"
#: The outcomes a job may report (``unknown`` / ``interrupted`` belong to the wrapper).
OUTCOMES = ("acted", "noop", "skipped", "error")
SUMMARY_MAX = 120


def clean_summary(summary: str) -> str:
    """*summary* on one line (every whitespace run one space), at most :data:`SUMMARY_MAX`
    characters (``…`` marks a cut)."""
    text = " ".join(str(summary).split())
    if len(text) <= SUMMARY_MAX:
        return text
    return text[: SUMMARY_MAX - 1].rstrip() + "…"


def report(outcome: str, summary: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Write ``<outcome> <summary>`` to ``$JOB_OUTCOME_FILE``; ``True`` when written.

    Unset or empty variable: nothing, ``False``. A failed write prints one stderr line and
    returns ``False``. An outcome outside :data:`OUTCOMES` is a programming error
    (:class:`ValueError`).
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"job outcome {outcome!r} is not one of {OUTCOMES}")
    path = (os.environ if env is None else env).get(OUTCOME_ENV, "")
    if not path:
        return False
    data = (f"{outcome} {clean_summary(summary)}".rstrip() + "\n").encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError as exc:
        print(f"job outcome not written ({OUTCOME_ENV}): {exc}", file=sys.stderr)
        return False
    return True


def plural(count: int, noun: str) -> str:
    """``1 job`` / ``3 jobs`` (*noun* takes a plain ``s``)."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
