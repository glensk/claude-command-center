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

from command_center import config, surface, tabsymbol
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
    assert got.tab_badge is None and got.tab_badge_gen is None  # no badge history either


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
    assert (got.tab_badge, got.tab_badge_gen) == (tabsymbol.read(SURFACE), SURFACE)


def test_shown_under_done_marker(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """tp#3593: the done marker takes the badge's slot, and `push_title` still confirms the
    core (no raw-write fallback in `bin/tab-title`, `ccc set-aim` reports the tab titled)."""
    _row(store, "s1", aim="decide history improvements")
    surface.apply(SURFACE, TTY, surface.Change(done=tabsymbol.DONE_MARKER))
    writes = osc_writes(monkeypatch)
    monkeypatch.setattr("command_center.store.Store", lambda *a, **k: store)
    monkeypatch.setattr(store, "close", lambda: None)
    session = store.get("s1")
    assert session is not None
    core = tabsymbol.push_title(session)
    assert core is not None and core.split(" ", 1)[0] in tabsymbol.PALETTE
    assert titles(writes) == [f"✅ {surface.strip_badge(core)}"]  # one symbol, no badge
    got = store.get("s1")
    assert got is not None and got.title_written == core


def test_a_marked_title_still_shows_the_core() -> None:
    assert tabsymbol._shows("🔴 🟫 x", "🟫 x")
    assert tabsymbol._shows("✅ x", "🟫 x")  # the marker in the badge slot (tp#3593)
    assert not tabsymbol._shows("x", "🟫 x")
    assert not tabsymbol._shows(None, "🟫 x")


def test_the_wait_marker_is_never_a_badge() -> None:
    assert "🔴" not in tabsymbol.PALETTE
    assert tabsymbol.DONE_MARKER.strip() not in tabsymbol.PALETTE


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


def _history(store: Store, sid: str) -> tuple[str | None, str | None]:
    got = store.get(sid)
    assert got is not None
    return got.tab_badge, got.tab_badge_gen


def test_each_session_keeps_its_own_badge_history_across_tabs(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sessions on one surface in succession, then a reused tty under a new surface
    key: each row keeps the badge its own tab showed, and a plan made for a surface the
    row has since left records nothing."""
    osc_writes(monkeypatch)
    _row(store, "a", aim="first", last_seen_pid=os.getpid())
    tabsymbol.sync_live(store)
    first = tabsymbol.read(SURFACE)
    assert first in tabsymbol.PALETTE and _history(store, "a") == (first, SURFACE)
    store.update_fields("a", done=True)  # its successor on the same surface takes over
    _row(store, "b", aim="second", last_seen_pid=os.getpid())
    tabsymbol.sync_live(store)
    assert _history(store, "b") == (first, SURFACE) and _history(store, "a") == (first, SURFACE)
    stale = store.get("b")
    assert stale is not None
    reused = "tty-ttys041-s200-0badcafe"  # the same tty, a new tab generation
    store.update_fields("a", term_surface="")  # the old binding was released
    store.update_fields("b", term_surface=reused)
    assert not tabsymbol.stamp_badge(store, stale, tabsymbol.PALETTE[-1], SURFACE)
    tabsymbol.assign(SURFACE)  # the old generation still holds its claim
    tabsymbol.sync_live(store)
    second = tabsymbol.read(reused)
    assert second in tabsymbol.PALETTE and second != first
    assert _history(store, "b") == (second, reused) and _history(store, "a") == (first, SURFACE)


def test_a_staff_tab_records_its_palette_badge_not_the_agent_symbol(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import staffrole

    monkeypatch.setattr(staffrole, "session_symbol", lambda _sid: "📧")
    monkeypatch.setattr(staffrole, "session_tab_name", lambda _sid: "mail desk")
    writes = osc_writes(monkeypatch)
    _row(store, "s1", aim="triage")
    tabsymbol.sync_live(store)
    assert titles(writes) == ["📧 mail desk"]
    badge = tabsymbol.read(SURFACE)
    assert badge in tabsymbol.PALETTE and _history(store, "s1") == (badge, SURFACE)
