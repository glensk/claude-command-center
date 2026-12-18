"""The lineage relay burst guard of ``continue-session start`` (tp#3484).

Regression: a facts-only successor re-ran its source's relay instruction six times, each
successor relaying again within minutes. These tests pin which inbound transfers count as
relays of a lineage, how they are timed and what the refusal says.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from command_center import config, relay_burst
from command_center.store import Store
from command_center.transfer_store import (
    DEFERRED,
    FAILED,
    FINALIZED,
    OPENED,
    Transfer,
    new_transfer_id,
)

NOW = 1_800_000_000_000
MIN = 60_000
WINDOW = 30 * MIN
SID = "0123abcd-0000-4000-8000-000000000000"

# Copied from the relay hook's cc_relay_park.py (``_RETRY_OUT_RE``, not importable here): a
# match there makes the hook retry, so the refusal must never match it.
_RETRY_OUT_RE = re.compile(
    r"\btransfer t[0-9a-f]{12}\b|not provably idle|in flight|is live in Claude|"
    r"concurrently|is not a live session"
)


def _hop(
    store: Store,
    source: str,
    target: str,
    at: int,
    state: str = FINALIZED,
    *,
    launched: int = 0,
    accepted: int = 0,
) -> None:
    row = store.create_transfer(
        Transfer(transfer_id=new_transfer_id(), source_session=source, target_session=target), at
    )
    store.conn.execute(
        "UPDATE transfers SET state = ?, target_launched_at = ?, accepted_at = ? "
        "WHERE transfer_id = ?",
        (state, launched, accepted, row.transfer_id),
    )
    store.conn.commit()


def _chain(store: Store, ages_min: list[int], end: str = SID) -> None:
    """A lineage ending in *end*, its last hop first: ``ages_min[0]`` is *end*'s relay."""
    sessions = [f"{end}-anc-{i}" for i in range(len(ages_min))][::-1] + [end]
    for i, age in enumerate(ages_min):
        _hop(store, sessions[-2 - i], sessions[-1 - i], NOW - age * MIN)


def _relays(store: Store, session: str = SID, limit: int = 100) -> list[relay_burst.Hop]:
    return relay_burst.recent_relays(store.conn, session, now_ms=NOW, window_ms=WINDOW, limit=limit)


@pytest.mark.parametrize(
    ("in_window", "limit", "refused"), [(2, 3, False), (3, 3, True), (5, 3, True), (3, 0, False)]
)
def test_check_refuses_at_the_limit(
    tmp_path: Path, in_window: int, limit: int, refused: bool
) -> None:
    """``relay_burst_max`` relays in the window refuse; fewer pass; ``0`` is off."""
    cfg = config.Config(relay_burst_max=limit, relay_burst_window_min=30)
    with Store(tmp_path / "s.db") as store:
        _chain(store, [1 + 2 * i for i in range(in_window)])
        burst = relay_burst.check(store, SID, now_ms=NOW, cfg=cfg)
    assert (burst is not None) is refused
    if burst is not None:
        assert len(burst.hops) == limit and burst.limit == limit and burst.window_ms == WINDOW
        assert burst.hops[0][1] == SID  # newest first


def test_which_hops_count_and_how_they_are_timed(tmp_path: Path) -> None:
    """Out-of-window, never-launched ``failed``, ``deferred`` and other-lineage rows never
    count; ``opened`` and launched ``failed`` rows do; a deferred row launched late is
    timed by its launch; an expired hop does not hide recent ancestors; cycles and long
    lineages end."""
    with Store(tmp_path / "s.db") as store:
        _chain(store, [1, 2, 40])  # the oldest is out of the window
        assert len(_relays(store)) == 2
        _hop(store, "other-a", "other-b", NOW - MIN)  # another lineage
        assert len(_relays(store)) == 2
        _hop(store, "x-src", "x-failed", NOW - MIN, FAILED)  # never launched
        _hop(store, "x-src2", "x-deferred", NOW - MIN, DEFERRED)
        assert not _relays(store, "x-failed") and not _relays(store, "x-deferred")
        _hop(store, "y-src", "y-opened", NOW - MIN, OPENED)
        _hop(store, "z-src", "z-launched", NOW - MIN, FAILED, launched=NOW - MIN)
        assert [h[3] for h in _relays(store, "y-opened")] == [OPENED]
        assert [h[3] for h in _relays(store, "z-launched")] == [FAILED]
        _hop(store, "d-src", "d-late", NOW - 300 * MIN, launched=NOW - 5 * MIN)
        assert [h[2] for h in _relays(store, "d-late")] == [NOW - 5 * MIN]
        _hop(store, "a-src", "a-acc", NOW - 300 * MIN, accepted=NOW - 4 * MIN)
        assert [h[2] for h in _relays(store, "a-acc")] == [NOW - 4 * MIN]
        _chain(store, [120, 5, 6], end="e-end")  # an expired hop in front of two recent ones
        assert [h[2] for h in _relays(store, "e-end")] == [NOW - 5 * MIN, NOW - 6 * MIN]
        _hop(store, "c-a", "c-b", NOW - MIN)
        _hop(store, "c-b", "c-a", NOW - 2 * MIN)  # a cycle
        assert len(_relays(store, "c-b")) == 2
        _chain(store, [0] * 60, end="long-end")
        assert len(_relays(store, "long-end")) == relay_burst.MAX_WALK


def test_message_never_matches_the_hook_retry_patterns(tmp_path: Path) -> None:
    """The refusal never makes the relay hook retry and never names the config knob."""
    with Store(tmp_path / "s.db") as store:
        _chain(store, [1, 2, 3])
        burst = relay_burst.check(store, SID, now_ms=NOW, cfg=config.Config())
    assert burst is not None
    text = relay_burst.message(burst, SID)
    assert f"error: {text}".startswith(relay_burst.REFUSAL_LINE)
    assert _RETRY_OUT_RE.search(text) is None
    assert "relay_burst" not in text and "config" not in text
    assert f"session {SID[:8]} is the 3rd relay of its lineage within 30 min" in text
    assert SID not in text  # sessions by their 8-char prefix
    assert "3 relays in 30 min (" in relay_burst.summary(burst)


@pytest.mark.parametrize(
    ("toml", "burst_max", "window"),
    [
        ("relay_burst_max = false\nrelay_burst_window_min = false", 3, 30),
        ("relay_burst_max = -1\nrelay_burst_window_min = -1", 3, 30),
        ('relay_burst_max = "x"\nrelay_burst_window_min = "x"', 3, 30),
        ("relay_burst_max = 2.0\nrelay_burst_window_min = 10.0", 3, 30),
        ("relay_burst_max = inf\nrelay_burst_window_min = inf", 3, 30),
        ("relay_burst_max = 101\nrelay_burst_window_min = 1441", 3, 30),
        ("relay_burst_max = 0\nrelay_burst_window_min = 0", 0, 30),
        ("relay_burst_max = 5\nrelay_burst_window_min = 60", 5, 60),
    ],
)
def test_config_falls_back_to_the_enabled_defaults(toml: str, burst_max: int, window: int) -> None:
    """Only the integer ``0`` turns the guard off; anything malformed keeps 3 / 30."""
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(toml + "\n", encoding="utf-8")
    config.invalidate_config_cache()
    cfg = config.load_config()
    assert (cfg.relay_burst_max, cfg.relay_burst_window_min) == (burst_max, window)
