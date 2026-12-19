"""Shared stubs of the landing-check tests: synthetic screens, a fake clock, fake probes."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from command_center import landing
from command_center.screenread import ScreenCell, ScreenRead, from_json

FIXTURE = Path(__file__).parent / "fixtures" / "session_owner_picker_2.1.352.json"
COLS = 60
#: The pid of the relaunched (destination) claude.
NEW_PID = 7654


def _cells(text: str, cols: int) -> tuple[ScreenCell, ...]:
    return tuple(ScreenCell(ch) for ch in text.ljust(cols))


def screen(*rows: str, cols: int = COLS) -> ScreenRead:
    """A ScreenRead of *rows* (plain text, padded to *cols*), cursor below the kept lines."""
    return ScreenRead(cols, (-1, -1), tuple(_cells(r, cols) for r in rows))


def composer_screen() -> ScreenRead:
    """Claude Code's idle input box: an empty ``❯`` line between two full-width rules."""
    return screen(
        " Claude Code",
        "",
        "❯ an earlier prompt",
        "",
        "─" * COLS,
        "❯ ",
        "─" * COLS,
        "  ? for shortcuts",
    )


def unknown_composer_screen() -> ScreenRead:
    """A lone rule over text: the composer parser reads mode ``unknown``."""
    return screen(" Claude Code", "", "─" * COLS, "  some text below one rule")


def picker_screen() -> ScreenRead:
    """The masked 2.1.352 picker fixture with its rule, title and exit option unmasked.

    Every other row keeps the fixture's masked text and layout; the three rows are
    overwritten in place (same columns), so the picker is read in the recorded layout.
    """
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    read = from_json(data)
    cols = read.cols
    rows = list(read.lines)
    rows[20] = tuple(ScreenCell("─") for _ in range(cols))
    rows[21] = _cells(f"  {landing.PICKER_TITLE}", cols)
    rows[26] = _cells(f"  ❯ {landing.PICKER_EXIT}", cols)
    return ScreenRead(cols, read.cursor, tuple(rows))


def lstart(epoch: float) -> str:
    """``ps -o lstart=`` of *epoch* (local time)."""
    return time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(epoch))


class Clock:
    """A monotonic clock that only moves when the observer sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += max(seconds, 0.001)


class Probes:  # pylint: disable=too-many-instance-attributes  # one knob per probe
    """Fake landing probes: a registry, ps facts, Ghostty lookups and screens.

    ``screens`` is consumed one per read (the last one repeats); ``started`` is the
    destination pid's start epoch (default: one minute after now, so it is fresh).
    """

    def __init__(
        self,
        *,
        tty: str,
        screens: Sequence[ScreenRead | None] = (),
        entries: Sequence[Any] = (),
        started: float | None = None,
        terminal_id: str = "T-9",
    ) -> None:
        self.tty = tty
        self.screens = list(screens)
        self.entries = list(entries)
        self.started = time.time() + 60 if started is None else started
        self.terminal_id = terminal_id
        self.reads: list[tuple[str, str, float]] = []
        self.timeouts: list[float] = []
        self.clock = Clock()

    def live_entries(self, _sid: str) -> list[Any]:
        return list(self.entries)

    def ps_table(self) -> dict[int, Any]:
        from command_center.snapshot import PsRow

        return {NEW_PID: PsRow(1, self.tty.removeprefix("/dev/"), "S+", "claude")}

    def pid_start(self, _pid: int) -> str:
        return lstart(self.started)

    def terminals_on_tty(self, tty: str, timeout: float) -> tuple[str, ...]:
        self.timeouts.append(timeout)
        return (self.terminal_id,) if tty == self.tty else ()

    def terminal_tty(self, terminal_id: str, timeout: float) -> str:
        self.timeouts.append(timeout)
        return self.tty if terminal_id == self.terminal_id else ""

    def screen(self, terminal_id: str, tty: str, timeout: float) -> ScreenRead | None:
        self.reads.append((terminal_id, tty, timeout))
        self.timeouts.append(timeout)
        if not self.screens:
            return None
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

    def deps(self) -> landing.LandingDeps:
        return landing.LandingDeps(
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            live_entries=self.live_entries,
            ps_table=self.ps_table,
            pid_start=self.pid_start,
            terminals_on_tty=self.terminals_on_tty,
            terminal_tty=self.terminal_tty,
            screen=self.screen,
        )
