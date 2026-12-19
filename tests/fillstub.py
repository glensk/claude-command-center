"""Shared namespaces and usage readings of the Codex fill tests (``test_codex_fill*.py``).

The offline model catalog is runnerstub's ``runner_known_model`` fixture; each module
requests it with ``pytestmark``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from conftest import SeatFixture
from runnerstub import _run_ns as _runner_ns
from seatfixture import live_reading

_HOUR = 3600


_DAY = 86400


# ── the headroom POOL (plan D4) ───────────────────────────────────────────────────
def _live(
    home: Path, *, five: float, week: float, now: int, age: int = 0, week_in: int = 3 * _DAY
) -> None:
    """Write a live usage cache for one seat (its week resets *week_in* s from *now*)."""
    live_reading(home, now=now, five=five, week=week, age=age, week_in=week_in)


# ── the runner ────────────────────────────────────────────────────────────────────
def _run_ns(seats: SeatFixture, **kw: object) -> argparse.Namespace:
    """The runner suite's `run` namespace, human output (no ``-j``)."""
    return _runner_ns(seats, **{"json": False, **kw})
