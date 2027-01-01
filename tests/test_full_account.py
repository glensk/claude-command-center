"""One "this account is full" rule in the relay pick, the seat-full file and a new job.

Every case writes the real usage cache and asks all three places, so a figure that one of
them calls full and another does not (an old reading at the line, before this rule) fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from command_center import config, quota, routing, seatfull, usagecache

NOW = 1_900_000_000
HOUR = 3600
LABELS = ("private", "work")
BOTH_WINDOWS = ["seven_day", "five_hour"]


class _Seats:
    """Two accounts with real cache files and a real config file."""

    def __init__(self, root: Path) -> None:
        self.dirs = {label: (root / label).resolve() for label in LABELS}
        self.app = config.app_home()
        self.app.mkdir(parents=True, exist_ok=True)
        self.threshold = 98.0

    def configure(self, threshold: int, *lines: str) -> None:
        """Write the settings: both gate windows, *threshold* and *lines*."""
        self.threshold = float(threshold)
        path = config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        text = [
            f"relay_switch_weekly_pct = {threshold}",
            'relay_switch_windows = ["seven_day", "five_hour"]',
            *lines,
        ]
        path.write_text("\n".join(text) + "\n", encoding="utf-8")
        config.invalidate_config_cache()

    def figure(
        self, label: str, pct: float, *, window: str = "seven_day", age: int = 60, left: int = HOUR
    ) -> None:
        """*pct* on *window*, *age* seconds old, ending *left* seconds from now; 10 % elsewhere."""
        windows = {
            "seven_day": {"used_percentage": 10.0, "resets_at": NOW + 86400},
            "five_hour": {"used_percentage": 10.0, "resets_at": NOW + HOUR},
        }
        windows[window] = {"used_percentage": pct, "resets_at": NOW + left}
        assert usagecache.write_usage(
            windows, account=label, app_home=self.app, account_dir=self.dirs[label], now=NOW - age
        )

    def check(self, base: str, *, full: bool, to: str) -> None:
        """All three places: is *base* full, and where does work based on it go?"""
        doc = seatfull.judge(self.app, self.dirs, self.threshold, BOTH_WINDOWS, NOW)
        assert doc["accounts"][base]["full"] is full
        rows = quota.claude_rows(self.dirs, NOW)
        assert rows[base].seat_full is full
        disabled = config.claude_disabled_accounts()
        pick = quota.pick_account(base, rows, now=NOW, disabled=disabled)
        assert (pick["account"], pick["full"]) == (to, full and to == base)
        assert routing.pick_job_account(NOW) == (to, str(self.dirs[to]))


@pytest.fixture(name="seats")
def _seats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Seats:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "private"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    seats = _Seats(tmp_path)
    monkeypatch.setattr(config, "claude_config_dirs", lambda: dict(seats.dirs))
    return seats


@pytest.fixture(name="base", params=LABELS)
def _base(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _other(base: str) -> str:
    return "work" if base == "private" else "private"


@pytest.mark.parametrize("threshold", [90, 98, 99])
@pytest.mark.parametrize("window", BOTH_WINDOWS)
@pytest.mark.parametrize("age", [60, 16 * 60, 3 * HOUR])
def test_full_from_the_threshold_until_the_window_ends(
    seats: _Seats, base: str, threshold: int, window: str, age: int
) -> None:
    other = _other(base)
    seats.configure(threshold, f'job_account = "{base}"')
    seats.figure(other, 10.0)
    for pct, full in ((threshold - 0.1, False), (float(threshold), True), (100.0, True)):
        seats.figure(base, pct, window=window, age=age)
        seats.check(base, full=full, to=other if full else base)
    # One second past the end the same figure proves nothing any more.
    usagecache._usage_path(seats.app, base, seats.dirs[base]).unlink()
    seats.figure(base, 100.0, window=window, age=age, left=-1)
    seats.check(base, full=False, to=base)


@pytest.mark.parametrize("case", ["no figure", "out of date", "blocked", "full", "switched off"])
@pytest.mark.parametrize("threshold", [90, 98, 99])
def test_a_full_account_stays_without_proven_room_elsewhere(
    seats: _Seats, base: str, threshold: int, case: str
) -> None:
    other = _other(base)
    off = [f'claude_accounts_disabled = ["{other}"]'] if case == "switched off" else []
    seats.configure(threshold, f'job_account = "{base}"', *off)
    seats.figure(base, 100.0, age=3 * HOUR)
    if case == "out of date":
        seats.figure(other, 10.0, age=quota.PICK_FRESH_SEC + 1)
    elif case != "no figure":
        seats.figure(other, float(threshold) if case == "full" else 10.0)
    if case == "blocked":
        quota.record_block(
            f"claude:{other}", blocked_until=NOW + HOUR, reason="limit", observed_at=NOW - 60
        )
    seats.check(base, full=True, to=base)


@pytest.mark.parametrize("policy", ["", "auto"])
def test_default_and_auto_pass_over_a_full_account(seats: _Seats, policy: str) -> None:
    """At 95 % the other account has room, though ``auto`` ranks both as nearly used up."""
    seats.configure(99, f'job_account = "{policy}"')
    seats.figure("private", 99.0, age=3 * HOUR, left=60)
    seats.figure("work", 95.0, left=86400)
    seats.check("private", full=True, to="work")
