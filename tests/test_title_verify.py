"""tp#1988: a tab title is recorded only once it is really on the tab; badges never thrash.

* ``title_written`` is stamped only from a title the composer wrote to the tty, never
  from a vetoed or failed write.
* 🔴 is the wait marker, so it is no badge: a 🔴-badged tab lost its badge to the
  marker's "off" strip (the badge-less ``random`` title of the report).
* A row whose process is gone claims no new badge: dozens of them outnumbered the
  palette and rotated every live tab's badge on each pass.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from titlestub import SURFACE, TTY, osc_writes, titles

from command_center import config, tabsymbol
from command_center.store import Store


@pytest.fixture(name="store")
def store_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    monkeypatch.setattr(config, "load_config", lambda: config.Config(aim_in_tab_title=True))
    s = Store(tmp_path / "verify.db")
    yield s
    s.close()


def _row(store: Store, sid: str, **fields: Any) -> None:
    fields.setdefault("term_tty", TTY)
    fields.setdefault("term_surface", SURFACE)
    store.ensure(sid, cwd="/r/repo")
    store.update_fields(sid, **fields)


@pytest.mark.parametrize("verified", [True, False])
def test_a_title_that_did_not_reach_the_tty_is_not_recorded(
    store: Store, monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    """A failed write (verified) or an identity-check veto (not verified) records nothing."""
    _row(store, "s1", aim="new aim", title_written="🟫 old aim")
    writes = osc_writes(monkeypatch, verified=verified, ok=False)
    tabsymbol.sync_live(store)
    assert len(writes) == int(verified)
    got = store.get("s1")
    assert got is not None and got.title_written == "🟫 old aim" and got.title_generation == 0


def test_an_explicit_aim_overrides_drift_and_records_the_written_title(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(store, "s1", aim="decide history improvements")
    store.update_fields("s1", title_written="🟫 random")
    writes = osc_writes(monkeypatch)
    monkeypatch.setattr("command_center.store.Store", lambda *a, **k: store)
    monkeypatch.setattr(store, "close", lambda: None)
    session = store.get("s1")
    assert session is not None
    core = tabsymbol.push_title(session)
    assert titles(writes) == [core]
    assert core is not None and core.endswith(" decide history improvements")
    got = store.get("s1")
    assert got is not None and got.title_written == core


def test_a_marked_title_still_shows_the_core() -> None:
    assert tabsymbol._shows("🔴 🟫 x", "🟫 x")
    assert not tabsymbol._shows("x", "🟫 x")
    assert not tabsymbol._shows(None, "🟫 x")


def test_the_wait_marker_is_never_a_badge() -> None:
    assert "🔴" not in tabsymbol.PALETTE


def test_a_dead_row_claims_no_new_badge(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    osc_writes(monkeypatch)
    dead, live = "tty-ttys051-s1-00000000", "tty-ttys052-s2-00000000"
    _row(
        store,
        "dead",
        aim="gone",
        term_tty="/dev/ttys051",
        term_surface=dead,
        last_seen_pid=2**22 + 7,
    )
    _row(
        store,
        "live",
        aim="here",
        term_tty="/dev/ttys052",
        term_surface=live,
        last_seen_pid=os.getpid(),
    )
    badged = tabsymbol.sync_live(store)
    assert badged == ["live"]
    assert tabsymbol.read(dead) is None and tabsymbol.read(live)
