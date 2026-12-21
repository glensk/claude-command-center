"""Per-tab badge assignment: idempotent, unique, recyclable."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from fakeiterm import install_fake_iterm2
from titlestub import SURFACE, TTY, ListStore, osc_writes, tab_session

from command_center import colors, iterm_api, iterm_conn, repos, surface, tabsymbol
from command_center.models import Session


@pytest.fixture(autouse=True)
def _tmp_symbol_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))


def test_palette_is_unique_and_ample() -> None:
    assert len(set(tabsymbol.PALETTE)) == len(tabsymbol.PALETTE)  # no duplicate badges
    assert len(tabsymbol.PALETTE) >= 20  # enough distinct badges for many concurrent tabs
    assert len(tabsymbol.PALETTE) == len(tabsymbol.BADGES)  # PALETTE derived from BADGES
    # Never the wait marker, nor the retired work/private markers (tp#3593).
    assert not {"🔴", "🟧", "🟦"} & set(tabsymbol.PALETTE)


def test_palette_front_loads_shape_and_color_diversity() -> None:
    """The first badges claimed must be maximally distinct (the same-folder case)."""
    badges = tabsymbol.BADGES
    shapes = [shape for _e, shape, _c in badges]
    families = [color for _e, _s, color in badges]

    # First 6 cover all 6 shapes before any shape repeats.
    assert len(set(shapes[:6])) == 6
    # First 8 are 8 distinct colors before any hue repeats.
    assert len(set(families[:8])) == 8
    # Only one red and one warm-yellow among the first six (avoid look-alikes early).
    assert families[:6].count("red") == 1
    assert families[:6].count("warm") == 1
    # No two adjacent badges share a shape or a color family.
    assert all(shapes[i] != shapes[i + 1] for i in range(len(shapes) - 1))
    assert all(families[i] != families[i + 1] for i in range(len(families) - 1))


def _assign_many(prefix: str, folder: str, count: int) -> list[str]:
    badges = [tabsymbol.assign(f"{prefix}{i}:{prefix}{i}", folder=folder) for i in range(count)]
    assert all(b is not None for b in badges)
    return [b for b in badges if b is not None]  # narrow for the type checker


def test_same_folder_tabs_get_distinct_shapes_and_colors() -> None:
    """Six tabs in one folder span all six shapes and six distinct colors."""
    badges = _assign_many("w0tX", "/repo/x", 6)
    assert len(set(badges)) == 6  # all distinct badges
    assert len({tabsymbol._SHAPE[b] for b in badges}) == 6  # all six shapes
    assert len({tabsymbol._COLOR[b] for b in badges}) == 6  # six distinct colors


def test_different_folders_optimize_independently() -> None:
    folder_a = _assign_many("w0tA", "/repo/a", 3)
    folder_b = _assign_many("w0tB", "/repo/b", 3)
    # Each folder's tabs are internally shape-distinct ...
    assert len({tabsymbol._SHAPE[x] for x in folder_a}) == 3
    assert len({tabsymbol._SHAPE[x] for x in folder_b}) == 3
    # ... and no badge is shared across all live tabs (global uniqueness).
    assert len(set(folder_a + folder_b)) == 6


def _seed_badge(iterm_session_id: str, badge: str, folder: str) -> None:
    """Pre-write a tab's badge + folder sidecar, as if it claimed it earlier."""
    directory = tabsymbol.cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    own = tabsymbol.slug(iterm_session_id)
    (directory / own).write_text(badge, encoding="utf-8")
    (directory / f"{own}.dir").write_text(folder, encoding="utf-8")


def test_new_tab_avoids_shapes_and_colors_used_by_other_folders() -> None:
    """A new tab derives its badge from *all* open symbols, not just same-folder ones.

    Seed five tabs (each in its own folder) that together wear triangle/circle/square
    and red/purple/blue/green — but no star/diamond/heart and no warm/brown/cyan/white.
    A brand-new tab in an empty folder must therefore SKIP the palette-earliest free
    badge (🟢 circle/green — both already worn elsewhere) and instead claim one whose
    shape AND color are unused across every open tab. The old folder-only algorithm
    would have handed it 🟢, reusing a live shape and color.
    """
    seeded = {
        "w0tS0:S0": ("🔺", "/repo/0"),  # triangle / red   (occupies the palette head)
        "w0tS1:S1": ("🟣", "/repo/1"),  # circle   / purple
        "w0tS2:S2": ("🔵", "/repo/2"),  # circle   / blue
        "w0tS3:S3": ("🟩", "/repo/3"),  # square   / green
        "w0tS4:S4": ("🟪", "/repo/4"),  # square   / purple
    }
    for iid, (badge, folder) in seeded.items():
        _seed_badge(iid, badge, folder)

    chosen = tabsymbol.assign("w0tNEW:NEW", folder="/repo/new")
    assert chosen is not None
    used_shapes = {tabsymbol._SHAPE[b] for b, _f in seeded.values()}
    used_colors = {tabsymbol._COLOR[b] for b, _f in seeded.values()}
    assert tabsymbol._SHAPE[chosen] not in used_shapes  # a shape no open tab wears
    assert tabsymbol._COLOR[chosen] not in used_colors  # a color no open tab wears


def test_assign_is_idempotent_per_tab() -> None:
    first = tabsymbol.assign("w0t1p0:UUID-A")
    second = tabsymbol.assign("w0t1p0:UUID-A")
    assert first in tabsymbol.PALETTE
    assert first == second


def test_distinct_tabs_get_distinct_badges() -> None:
    a = tabsymbol.assign("w0t0p0:A")
    b = tabsymbol.assign("w0t1p0:B")
    c = tabsymbol.assign("w0t2p0:C")
    assert len({a, b, c}) == 3


def test_first_claim_takes_palette_head() -> None:
    assert tabsymbol.assign("w0t0p0:A") == tabsymbol.PALETTE[0]
    assert tabsymbol.assign("w0t1p0:B") == tabsymbol.PALETTE[1]


def test_read_returns_assigned_and_none_for_unknown() -> None:
    assert tabsymbol.read("w0t0p0:A") is None
    assigned = tabsymbol.assign("w0t0p0:A")
    assert tabsymbol.read("w0t0p0:A") == assigned


def test_read_and_assign_handle_empty_id() -> None:
    assert tabsymbol.read(None) is None
    assert tabsymbol.read("") is None
    assert tabsymbol.assign(None) is None


def test_slug_matches_zsh_transform() -> None:
    assert tabsymbol.slug("w0t1p0:ABCD-EF") == "w0t1p0_ABCD-EF"


def test_cell_is_fixed_width_badge_or_blank() -> None:
    assert tabsymbol.cell("w0t0p0:A") == "   "  # unassigned -> blank pad (3 cols)
    badge = tabsymbol.assign("w0t0p0:A")
    assert tabsymbol.cell("w0t0p0:A") == f"{badge} "


def test_cell_show_false_hides_badge() -> None:
    """A non-live session (parked/finished) renders blank even with a badge on file."""
    badge = tabsymbol.assign("w0t0p0:B")
    assert tabsymbol.cell("w0t0p0:B") == f"{badge} "  # live -> badge shown
    assert tabsymbol.cell("w0t0p0:B", show=False) == "   "  # not live -> same-width blank


# --------------------------------------------------------------------------- #
# deterministic per-repo symbol + cell_for (live cache override else deterministic)
# --------------------------------------------------------------------------- #
def test_symbol_for_repo_is_deterministic_and_in_palette() -> None:
    a = tabsymbol.symbol_for_repo("/Users/x/sdsc/runai-cscs")
    assert a in tabsymbol.PALETTE
    assert a == tabsymbol.symbol_for_repo("/Users/x/sdsc/runai-cscs")  # stable across calls


def test_symbol_for_repo_distinct_repos_usually_differ() -> None:
    paths = [f"/Users/x/cat/repo-{i}" for i in range(8)]
    symbols = {tabsymbol.symbol_for_repo(r) for r in paths}
    assert len(symbols) >= 6  # 24-slot palette → 8 repos almost always spread out


def test_symbol_for_repo_empty_is_blank() -> None:
    assert tabsymbol.symbol_for_repo("") == ""
    assert tabsymbol.symbol_for_repo("   ") == ""


def test_cell_for_falls_back_to_deterministic_without_cache() -> None:
    cwd = "/Users/x/repo-a"
    expected = tabsymbol.symbol_for_repo(cwd)
    # No iTerm cache entry for this id → deterministic per-repo symbol is shown.
    assert tabsymbol.cell_for("w0t0p0:NOPE", cwd, live=True) == f"{expected} "
    # Parked (live=False) also shows the deterministic symbol (repo identity, not a tab).
    assert tabsymbol.cell_for("w0t0p0:NOPE", cwd, live=False) == f"{expected} "


def test_cell_for_live_cache_overrides_deterministic() -> None:
    cwd = "/Users/x/repo-a"
    badge = tabsymbol.assign("w0t0p0:UUID-A")  # claims the palette head 🔺
    assert badge is not None
    # A LIVE row shows the claimed iTerm badge (the author's real assignment wins).
    assert tabsymbol.cell_for("w0t0p0:UUID-A", cwd, live=True) == f"{badge} "
    # A non-live row ignores the (now meaningless) tab cache and uses the deterministic one.
    assert tabsymbol.cell_for("w0t0p0:UUID-A", cwd, live=False) == (
        f"{tabsymbol.symbol_for_repo(cwd)} "
    )


def test_cell_for_blank_when_no_cwd() -> None:
    assert tabsymbol.cell_for(None, "", live=False) == "   "  # nothing to key on → blank pad


def test_passing_the_resolved_root_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """*root* is a pure optimisation: the SAME badge, minus one config read per row.

    The TUI and ``ccc ls`` resolve the repo tree once per listing and hand it down; a
    one-shot caller (the shell hook) still omits it. Both spellings must key identically,
    inside the tree AND outside it, or a row and its tab would disagree.
    """
    monkeypatch.setenv("GIT_BASE", "/repo-root")
    root = repos.repo_root()
    for cwd in ("/repo-root/cat/repo-a", "/repo-root/cat/repo-a/tickets", "/elsewhere/scratch"):
        assert tabsymbol.symbol_for_repo(cwd, root) == tabsymbol.symbol_for_repo(cwd)
        assert tabsymbol.cell_for("w0t0p0:NOPE", cwd, live=True, root=root) == tabsymbol.cell_for(
            "w0t0p0:NOPE", cwd, live=True
        )
        assert tabsymbol.cell_for("w0t0p0:NOPE", cwd, live=False, root=root) == tabsymbol.cell_for(
            "w0t0p0:NOPE", cwd, live=False
        )


def test_palette_exhaustion_reclaims_oldest() -> None:
    ids = [f"w0t{i}p0:ID{i}" for i in range(len(tabsymbol.PALETTE))]
    claimed = [tabsymbol.assign(i) for i in ids]
    assert set(claimed) == set(tabsymbol.PALETTE)  # every palette slot used
    overflow = tabsymbol.assign("w0t99p0:OVERFLOW")
    assert overflow in tabsymbol.PALETTE  # still gets a badge, no crash


# --------------------------------------------------------------------------- #
# claim: the collision-safe inheritance path
# --------------------------------------------------------------------------- #
PRED, SUCC = "tty-pred:P", "tty-succ:S"


def _claims() -> dict[str, str]:
    """Every tab's claim on disk (``slug → badge``), temp files and sidecars excluded."""
    directory = tabsymbol.cache_dir()
    return {
        p.name: p.read_text(encoding="utf-8").strip()
        for p in directory.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix != ".dir"
    }


@pytest.mark.parametrize("failure", ["lock", "unreadable", "write"])
def test_claim_failure_keeps_the_old_claim(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed lock, an unreadable claim of another tab or a failed publish returns None
    and leaves the tab's previous badge (and every other file) exactly as it was."""
    old, wanted = tabsymbol.PALETTE[1], tabsymbol.PALETTE[0]  # *wanted* is free
    _seed_badge(SUCC, old, "/repo/s")
    _seed_badge("tty-other:O", tabsymbol.PALETTE[2], "/repo/o")
    if failure == "lock":

        def refuse(*_a: Any) -> None:
            raise OSError("no lock")

        monkeypatch.setattr(tabsymbol.fcntl, "flock", refuse)
    elif failure == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        (tabsymbol.cache_dir() / "tty-other_O").chmod(0)
    else:

        def no_replace(*_a: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(tabsymbol.os, "replace", no_replace)
    assert tabsymbol.claim(SUCC, wanted, "/repo/s") is None
    (tabsymbol.cache_dir() / "tty-other_O").chmod(0o644)
    assert tabsymbol.read(SUCC) == old
    assert sorted(p.name for p in tabsymbol.cache_dir().iterdir()) == [
        ".lock",
        "tty-other_O",
        "tty-other_O.dir",
        "tty-succ_S",
        "tty-succ_S.dir",
    ]


def test_claim_takes_a_free_or_shared_badge_else_keeps_or_picks_a_like_one() -> None:
    purple = "🟪"
    _seed_badge(PRED, purple, "/repo/p")
    assert tabsymbol.claim(SUCC, purple, "/repo/s", share_with=PRED) == purple
    assert _claims() == {"tty-pred_P": purple, "tty-succ_S": purple}  # shared while both open
    # Held by a tab that is not the caller's predecessor: never shared.
    other = tabsymbol.claim("tty-third:T", purple, "/repo/t", share_with="tty-x:X")
    assert other is not None and other != purple
    assert tabsymbol._COLOR[other] == "purple"  # but the same colour family
    # A tab that already wears a distinct badge keeps it rather than picking anew.
    assert tabsymbol.claim("tty-third:T", purple, "/repo/t") == other
    # Free again once the predecessor's claim is gone.
    (tabsymbol.cache_dir() / "tty-pred_P").unlink()
    (tabsymbol.cache_dir() / "tty-succ_S").unlink()
    assert tabsymbol.claim("tty-third:T", purple, "/repo/t") == purple
    assert tabsymbol.read("tty-third:T") == purple


def test_pick_prefers_the_like_colour_then_shape_after_folder_distinctness() -> None:
    pick = tabsymbol._pick
    assert tabsymbol._COLOR[pick({"🟪"}, {"🟪": "/o"}, "/f", like="🟪") or ""] == "purple"
    purples = {"🟪", "🟣", "💜"}  # the whole purple family is taken: same shape next
    got = pick(purples, dict.fromkeys(purples, "/o"), "/f", like="🟪")
    assert tabsymbol._SHAPE[got or ""] == "square"
    # A purple sibling in the tab's own folder outranks the colour preference.
    got = pick({"🟪", "🟣"}, {"🟪": "/o", "🟣": "/f"}, "/f", like="🟪")
    assert tabsymbol._COLOR[got or ""] != "purple"
    assert pick(set(), {}, "/f") == pick(set(), {}, "/f", like=None) == tabsymbol.PALETTE[0]


def test_concurrent_claimants_of_one_badge_get_distinct_badges() -> None:
    """Two successors claiming the same free badge at once: the lock serialises them, the
    first wins it, the second gets a distinct one — never a duplicate."""
    wanted = tabsymbol.PALETTE[3]
    results: dict[str, str | None] = {}

    def run(key: str) -> None:
        results[key] = tabsymbol.claim(key, wanted, "/repo/same")

    keys = ["tty-a:A", "tty-b:B"]
    threads = [threading.Thread(target=run, args=(key,)) for key in keys]
    with surface.dir_lock(tabsymbol.cache_dir()) as locked:
        assert locked
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(0.2)
        assert all(thread.is_alive() for thread in threads)  # both wait for the lock
    for thread in threads:
        thread.join(10)
    got = {results[key] for key in keys}
    assert wanted in got and len(got) == 2 and None not in got
    assert set(_claims().values()) == got


def _fill_palette() -> list[str]:
    ids = [f"w0t{i}p0:ID{i}" for i in range(len(tabsymbol.PALETTE))]
    assert {tabsymbol.assign(i, folder=f"/repo/{i}") for i in ids} == set(tabsymbol.PALETTE)
    return ids


def _age(*keys: str) -> None:
    """Make *keys* the least-recently-touched claims, first in line for eviction."""
    for n, key in enumerate(keys):
        os.utime(tabsymbol.cache_dir() / tabsymbol.slug(key), (1 + n, 1 + n))


def test_full_palette_never_duplicates_nor_evicts_an_inherited_claim() -> None:
    """During the overlap the shared badge is never evicted (neither holder) and a claim
    with no free badge returns None without evicting; after the predecessor's cleanup the
    protected successor is skipped although it is the oldest claim."""
    ids = _fill_palette()
    pred = ids[2]
    shared = tabsymbol.read(pred)
    assert tabsymbol.claim(SUCC, shared, "/repo/s", share_with=pred) == shared
    taken = tabsymbol.read(ids[5])
    before = _claims()
    assert tabsymbol.claim("tty-late:L", taken, "/repo/l") is None  # full: no eviction
    assert _claims() == before
    _age(pred, SUCC)
    new = tabsymbol.assign("w0t90p0:NEW", folder="/repo/n", protected=[SUCC])
    claims = _claims()
    assert new != shared and claims[tabsymbol.slug(pred)] == claims["tty-succ_S"] == shared
    assert len(claims) == len(before)  # exactly one ordinary tab was evicted
    assert sorted(claims.values()) == sorted([*tabsymbol.PALETTE, shared])
    # The predecessor's tab closes and is swept: the successor alone holds the badge.
    (tabsymbol.cache_dir() / tabsymbol.slug(pred)).unlink()
    _age(SUCC)
    assert tabsymbol.assign("w0t91p0:NEW2", folder="/repo/m", protected=[SUCC]) != shared
    claims = _claims()
    assert claims["tty-succ_S"] == shared
    assert sorted(claims.values()) == sorted(tabsymbol.PALETTE)  # no duplicate


_START = "Sat Dec 19 13:16:53 2026"


def _surface_palette(monkeypatch: pytest.MonkeyPatch, dead: set[int]) -> list[str]:
    """Fill the palette with Ghostty surface claims (leader pid 1000+i); a fake ``ps`` shows
    every leader but those in *dead* alive with its start stamp. Returns the keys, oldest
    first."""
    keys = [
        surface.surface_key(f"/dev/ttys{i:03d}", leader=1000 + i, leader_start=_START)
        for i in range(len(tabsymbol.PALETTE))
    ]
    procs = {1000 + i: (f"ttys{i:03d}", _START) for i in range(len(keys)) if 1000 + i not in dead}
    monkeypatch.setattr(surface, "read_procs", lambda: procs)
    assert {tabsymbol.assign(k, folder=f"/repo/{k}") for k in keys} == set(tabsymbol.PALETTE)
    _age(*keys)
    return keys


@pytest.mark.parametrize("dead", [set(), {1003, 1007}])
def test_full_palette_reaps_closed_tabs_and_never_evicts_an_open_one(
    monkeypatch: pytest.MonkeyPatch, dead: set[int]
) -> None:
    """tp#3515: on a palette full of Ghostty surface claims a new tab first drops the claims
    of closed tabs (leader gone) and takes a freed badge; with every tab open it gets no
    badge (None) and the oldest open tab keeps its badge, instead of losing it by mtime."""
    keys = _surface_palette(monkeypatch, dead)
    before = _claims()
    new = surface.surface_key("/dev/ttys099", leader=1099, leader_start=_START)
    got = tabsymbol.assign(new, folder="/repo/new")
    claims = _claims()
    gone = {tabsymbol.slug(keys[pid - 1000]) for pid in dead}
    assert set(before) - set(claims) == gone  # only closed tabs lost their claim
    assert all(claims[name] == before[name] for name in set(before) - gone)
    if dead:
        assert got in {before[name] for name in gone}
    else:
        assert got is None and new not in claims


def test_full_palette_evicts_an_iterm_claim_before_no_badge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unprovable iTerm-id claim stays evictable by age; a live surface claim never is."""
    keys = _surface_palette(monkeypatch, set())
    last = tabsymbol.slug(keys[-1])
    iterm_badge = _claims()[last]
    (tabsymbol.cache_dir() / last).unlink()
    assert tabsymbol.assign("w0t1p0:ITERM", folder="/repo/i") == iterm_badge
    _age("w0t1p0:ITERM", *keys[:-1])
    assert tabsymbol.assign("w0t2p0:NEW", folder="/repo/n") == iterm_badge
    assert "w0t1p0_ITERM" not in _claims()


# --------------------------------------------------------------------------- #
# title-sync: assign-if-missing + marker-preserving push to the iTerm tab
# --------------------------------------------------------------------------- #
def test_title_core_matches_zsh_hook_format() -> None:
    """The core is ``"<badge> <leaf>"`` — the same shape the zsh chpwd hook sets."""
    _cat, leaf = colors.folder_split("/Users/x/repo")
    assert tabsymbol.title_core("🟨", "/Users/x/repo") == f"🟨 {leaf}"


def test_wait_marker_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_WAIT_MARKER", raising=False)
    assert tabsymbol._wait_marker(None) == "🔴 "  # default
    monkeypatch.setenv("CLAUDE_WAIT_MARKER", "⏳ ")
    assert tabsymbol._wait_marker(None) == "⏳ "  # env override
    assert tabsymbol._wait_marker("X ") == "X "  # explicit arg wins over env


def test_seed_title_assigns_badge_and_pushes_core(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = osc_writes(monkeypatch)
    surface.apply(SURFACE, TTY, surface.Change(wait="🔴 "))  # the tab already waits
    badge = tabsymbol.seed_title(SURFACE, "/Users/x/repo", session=tab_session())
    assert badge in tabsymbol.PALETTE
    assert tabsymbol.read(SURFACE) == badge  # persisted for the TUI row to read
    _cat, leaf = colors.folder_split("/Users/x/repo")
    assert writes == [(TTY, f"\033]2;🔴 {leaf}\007")]  # the marker is kept, in the badge slot


def test_seed_title_noop_without_a_tab_key(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = osc_writes(monkeypatch)
    assert tabsymbol.seed_title(None, "/Users/x/repo", session=tab_session()) is None
    assert tabsymbol.seed_title("", "/Users/x/repo", session=tab_session()) is None
    assert not writes  # nothing to key on -> no write


def _row(sid: str, n: int, **kw: Any) -> Session:
    return tab_session(
        sid,
        cwd=f"/Users/x/r{sid}",
        term_tty=f"/dev/ttys06{n}",
        term_surface=f"tty-ttys06{n}-t{sid}",
        **kw,
    )


def test_sync_live_badges_every_live_session_and_skips_done_and_keyless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = osc_writes(monkeypatch)
    store = ListStore(
        _row("a", 1),
        _row("b", 2),
        _row("c", 3, done=True),  # skipped
        Session("d", cwd="/Users/x/rd"),  # no tab key -> skipped
    )
    badged = tabsymbol.sync_live(store)  # type: ignore[arg-type]
    assert set(badged) == {"a", "b"}  # only live sessions with a tab key
    # Each session now has a persisted badge that its title is built from.
    for sid, n in (("a", 1), ("b", 2)):
        badge = tabsymbol.read(f"tty-ttys06{n}-t{sid}")
        assert badge in tabsymbol.PALETTE
        _cat, leaf = colors.folder_split(f"/Users/x/r{sid}")
        assert (f"/dev/ttys06{n}", f"\033]2;{badge} {leaf}\007") in writes
    assert len(writes) == 2


def test_sync_live_no_write_when_nothing_to_badge(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = osc_writes(monkeypatch)
    store = ListStore(Session("d", cwd="/Users/x/rd"))  # no tab keys at all
    assert not tabsymbol.sync_live(store)  # type: ignore[arg-type]
    assert not writes


def test_title_core_appends_clipped_aim() -> None:
    _cat, leaf = colors.folder_split("/Users/x/repo")
    assert tabsymbol.title_core("🟨", "/Users/x/repo", "ship X") == f"🟨 {leaf} 🎯 ship X"
    long = tabsymbol.title_core("🟨", "/Users/x/repo", "a" * 80 + "\nsecond line")
    assert long.endswith("…") and "second" not in long


def test_badge_for_uuid_matches_any_tab_prefix(tmp_path: Path) -> None:
    """The API only knows the UUID; the cache key carries a (stale-able) ``wNtNpN`` prefix."""
    cache = tmp_path / "iterm-tab-symbol"
    cache.mkdir()
    (cache / "w0t3p0_ABC-123").write_text("🟤\n", encoding="utf-8")
    (cache / "w0t3p0_ABC-123.dir").write_text("notion-api", encoding="utf-8")
    assert tabsymbol.badge_for_uuid("ABC-123") == "🟤"
    assert tabsymbol.badge_for_uuid("NOPE") is None
    assert tabsymbol.badge_for_uuid("") is None


def test_healed_title_prefixes_once_and_replaces_stale_badge() -> None:
    assert tabsymbol.healed_title("pitch", "🔷") == "🔷 pitch"
    assert tabsymbol.healed_title("🔷 pitch", "🔷") is None  # already badged: leave it
    assert tabsymbol.healed_title("pitch", None) is None  # no badge for the tab
    stale = next(b for b in tabsymbol.PALETTE if b != "🔷")
    assert tabsymbol.healed_title(f"{stale} pitch", "🔷") == "🔷 pitch"  # recycled badge


def test_rename_callback_uses_first_badged_session(tmp_path: Path) -> None:
    cache = tmp_path / "iterm-tab-symbol"
    cache.mkdir()
    (cache / "w1t2p1_SPLIT").write_text("🟢", encoding="utf-8")
    rename = tabsymbol._rename_with_badge
    assert rename("LuckyLuke", ["UNBADGED", "SPLIT"]) == "🟢 LuckyLuke"
    assert rename("LuckyLuke", ["UNBADGED"]) is None


def test_watch_closes_a_timed_out_connection_and_the_last_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out op's socket is closed (``drop`` awaited); ``finally`` closes the last one."""

    class _Socket:
        def __init__(self) -> None:
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    async def _connect(n: int) -> Any:
        conn = type("Conn", (), {})()
        conn.n = n
        conn.websocket = _Socket()
        return conn

    install_fake_iterm2(monkeypatch, _connect)
    closed: list[Any] = []
    real_close = iterm_conn.close_connection

    async def _spy(connection: Any) -> None:
        closed.append(connection)
        await real_close(connection)

    monkeypatch.setattr(iterm_conn, "close_connection", _spy)
    links: list[Any] = []
    real_link = iterm_api.CookieItermLink

    def _factory() -> Any:
        link: Any = real_link(running=lambda: True, cookie=lambda: ("c", "k"))
        calls = {"n": 0}

        async def _retitle(_rename: Any) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                await asyncio.sleep(30)  # the first op wedges and times out
            return 0

        link.retitle_overridden_tabs = _retitle
        link.drop = mock.AsyncMock(wraps=link.drop)
        links.append(link)
        return link

    monkeypatch.setattr(iterm_api, "CookieItermLink", _factory)
    monkeypatch.setattr(tabsymbol, "_WATCH_RETRY_SEC", 0)
    monkeypatch.setattr(tabsymbol, "_WATCH_OP_TIMEOUT_SEC", 0.05)
    assert tabsymbol.watch(0, iterations=2) == 0
    assert len(links) == 1
    link = links[0]
    link.drop.assert_awaited()
    assert [c.n for c in closed] == [1, 2]  # the timed-out conn-1, then conn-2 in finally
    assert all(c.websocket.closed == 1 for c in closed)
    assert not link.ready


def test_recorded_badge_prefers_history_and_recovers_a_pre_upgrade_row_once(
    tmp_path: Path,
) -> None:
    """History wins without any cache; a row from before the history is recovered only
    when its last written title leads with its tab's cached badge, then stamped."""
    from command_center.store import Store

    first, other = tabsymbol.PALETTE[0], tabsymbol.PALETTE[1]
    kept = tab_session(tab_badge=other, tab_badge_gen="gone-surface", term_surface="")
    assert tabsymbol.recorded_badge(kept) == other  # no cache file, no binding needed
    legacy = tab_session(title_written=f"{first} repo")
    assert tabsymbol.recorded_badge(legacy) is None  # nothing cached for its tab
    assert tabsymbol.assign(SURFACE) == first
    assert tabsymbol.recorded_badge(tab_session(title_written=f"{other} repo")) is None
    assert tabsymbol.recorded_badge(tab_session(title_written="📧 mail desk")) is None
    with Store(tmp_path / "rec.db") as store:
        store.ensure("s", cwd="/Users/x/repo")
        store.update_fields("s", term_surface=SURFACE, title_written=f"{first} repo")
        row = store.get("s")
        assert row is not None and tabsymbol.recorded_badge(row, store) == first
        (tabsymbol.cache_dir() / SURFACE).unlink()
        got = store.get("s")
        assert got is not None and (got.tab_badge, got.tab_badge_gen) == (first, SURFACE)
        assert tabsymbol.recorded_badge(got) == first  # from the history now
