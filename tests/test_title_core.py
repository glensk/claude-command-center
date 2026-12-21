"""Tab-title precedence (staff name; badge → AIM words → name) and the hand-set-title freeze."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from titlestub import ListStore, osc_writes, tab_session, titles

from command_center import config, surface, tab_titles, tabsymbol
from command_center.models import Session

LEAF = tabsymbol.title_core("🟨", "/Users/x/repo").split(" ", 1)[1]


def test_without_a_name_the_folder_leaf_shows() -> None:
    assert tabsymbol.title_core("🟨", "/Users/x/repo") == f"🟨 {LEAF}"
    assert tabsymbol.title_core("🟨", "/Users/x/repo", name="  ") == f"🟨 {LEAF}"


def test_name_replaces_the_leaf_and_precedes_the_aim() -> None:
    assert tabsymbol.title_core("🟨", "/Users/x/repo", name="voice bridge") == "🟨 voice bridge"
    assert (
        tabsymbol.title_core("🟨", "/Users/x/repo", "ship X", name="voice bridge")
        == "🟨 voice bridge 🎯 ship X"
    )
    # left-to-right precedence: a narrow tab truncates the AIM first
    title = tabsymbol.title_core("🟨", "/Users/x/repo", "a" * 80, name="voice bridge")
    assert title.index("🟨") < title.index("voice bridge") < title.index("🎯")


@pytest.fixture(name="writes")
def writes_fixture(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    monkeypatch.setattr(config, "load_config", lambda: config.Config(aim_in_tab_title=True))
    return osc_writes(monkeypatch)


@pytest.mark.parametrize("origin", ["", "manual"])
def test_push_title_shows_the_aim_words(writes: list[tuple[str, str]], origin: str) -> None:
    """A name, hand-set or generated, is never shown (tp#1808): the AIM words are."""
    session = tab_session(aim="ship X", canonical_name="voice bridge", canonical_name_origin=origin)
    core = tabsymbol.push_title(session)
    [title] = titles(writes)
    assert core == title and title.endswith(" ship X")
    assert "voice bridge" not in title and "🎯" not in title


@pytest.mark.parametrize("origin", ["llm", "fallback", ""])
def test_generated_or_unnamed_shows_the_aim_words(origin: str) -> None:
    cfg = config.Config(aim_in_tab_title=True)
    name = "voice bridge" if origin else None
    session = Session(
        session_id="s",
        cwd="/Users/x/repo",
        aim="ship X",
        canonical_name=name,
        canonical_name_origin=origin,
    )
    assert tabsymbol._session_core(session, "🟨", cfg) == "🟨 ship X"


@pytest.mark.parametrize("origin", ["manual", "llm", ""])
def test_aim_in_tab_title_off_never_shows_the_aim(origin: str) -> None:
    cfg = config.Config(aim_in_tab_title=False)
    name = "voice bridge" if origin else None
    session = Session(
        session_id="s",
        cwd="/Users/x/repo",
        aim="ship X",
        canonical_name=name,
        canonical_name_origin=origin,
    )
    assert (
        tabsymbol._session_core(session, "🟨", cfg) == f"🟨 {LEAF}"
    )  # a name is never shown (tp#1808)


def test_manual_name_with_names_off_shows_the_aim_words() -> None:
    """A hand-set name is not shown (tp#1808), so the AIM words show."""
    cfg = config.Config(aim_in_tab_title=True)
    session = Session(
        session_id="s",
        cwd="/Users/x/repo",
        aim="ship X",
        canonical_name="zoho ticket solver",
        canonical_name_origin="manual",
    )
    assert tabsymbol._session_core(session, "🟨", cfg) == "🟨 ship X"


def test_names_off_keeps_the_leaf(
    writes: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "load_config", config.Config)
    tabsymbol.push_title(tab_session(canonical_name="voice bridge"))
    assert titles(writes)[0].endswith(f" {LEAF}")


def test_manual_tab_is_never_overwritten(writes: list[tuple[str, str]]) -> None:
    session = tab_session(
        canonical_name="sauna talk", canonical_name_origin="manual-tab", title_written="🟨 old"
    )
    assert tabsymbol.push_title(session) is None
    tabsymbol.seed_title(session.term_surface, "/Users/x/repo", session=session)
    tabsymbol.sync_live(ListStore(session))  # type: ignore[arg-type]
    assert not writes


def test_an_unchanged_title_is_written_once_but_an_aim_change_forces_it(
    writes: list[tuple[str, str]],
) -> None:
    """The sync skips a title it already wrote; `ccc set-aim` and `--sync --force` re-write it."""
    session = tab_session(aim="decide history improvements")
    tabsymbol.sync_live(ListStore(session))  # type: ignore[arg-type]
    tabsymbol.sync_live(ListStore(session))  # type: ignore[arg-type]
    assert len(titles(writes)) == 1
    tabsymbol.push_title(session)
    # A forced repeat sends a one-space-longer title first: Ghostty ignores a repeated
    # OSC 2 title, so only a change repaints a tab that dropped it.
    first, bump, again = titles(writes)
    assert bump == f"{first} " and again == first
    assert again.endswith(" decide history improvements")
    # `ccc tab-symbol --sync --force`: a terminal that dropped the titles gets them again.
    tabsymbol.sync_live(ListStore(session), force=True)  # type: ignore[arg-type]
    assert titles(writes)[3:] == [bump, first]


def test_an_unverified_tty_gets_no_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry identity check vetoes a write to a tty the session no longer runs on."""
    writes = osc_writes(monkeypatch, verified=False)
    assert tabsymbol.push_title(tab_session(aim="ship X")) is None
    assert not writes


def test_reader_parses_records() -> None:
    raw = "U1\x1f/dev/ttys001\x1f🔴 🟨 voice\x1eu2\x1f/dev/ttys002\x1fx\x1e\n"
    panes = tab_titles.parse_panes(raw)
    assert panes == [
        tab_titles.ItermPane("U1", "/dev/ttys001", "🔴 🟨 voice"),
        tab_titles.ItermPane("U2", "/dev/ttys002", "x"),
    ]


def test_one_owner_per_tab_prefers_the_live_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import store as store_mod

    monkeypatch.setattr(store_mod, "pid_alive", lambda pid: pid == 42)
    dead_recent = Session(
        session_id="dead", iterm_session_id="w0t0p0:U", last_seen_pid=7, last_response_at=99
    )
    live_old = Session(
        session_id="live", iterm_session_id="w1t2p0:u", last_seen_pid=42, last_response_at=1
    )
    assert [s.session_id for s in tabsymbol.tab_owners([dead_recent, live_old])] == ["live"]


@pytest.mark.parametrize(
    ("aim", "title"),
    [
        ("fix decide: tp#1363, #1364", "🟨 fix decide"),
        ("tp#1363, #1364: fix decide", "🟨 fix decide"),
        ("review the hook of tp#5: tp#9", "🟨 review the hook of tp#5"),
        ("tp#1363", "🟨 tp#1363"),  # tp#2211: an ids-only AIM shows its ids, not the leaf
    ],
)
def test_the_tab_shows_the_aim_words_without_the_item_run(aim: str, title: str) -> None:
    """tp#1366: `<few words>: tp#N` titles the tab `<badge> <few words>`."""
    cfg = config.Config(aim_in_tab_title=True)
    session = Session(session_id="s", cwd="/Users/x/repo", aim=aim)
    assert tabsymbol._session_core(session, "🟨", cfg) == title


def test_a_staff_session_title_is_its_agent_symbol_and_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """tp#1366: no badge, no AIM — the agent.yaml symbol and tab_name and nothing else."""
    staff = tmp_path / "staff" / "zoho-solver"
    staff.mkdir(parents=True)
    (staff / "agent.yaml").write_text('name: zoho-solver\ntab_name: "zoho-agent"\nsymbol: "🎫"\n')
    roles = tmp_path / "tp" / "session-role"
    roles.mkdir(parents=True)
    (roles / "s").write_text("zoho-solver\n")
    monkeypatch.setenv("TP_STAFF_ROOT", str(tmp_path / "staff"))
    monkeypatch.setenv("TP_CACHE_DIR", str(tmp_path / "tp"))
    cfg = config.Config(aim_in_tab_title=True)
    session = Session(
        session_id="s",
        cwd="/Users/x/repo",
        aim="answer tickets: tp#1236, #1177",
        canonical_name="zoho overseer",
        canonical_name_origin="llm",
    )
    assert tabsymbol._session_core(session, "🎫", cfg) == "🎫 zoho-agent"
    assert tabsymbol._session_core(session, "🎫", config.Config()) == "🎫 zoho-agent"
    (staff / "agent.yaml").write_text("name: zoho-solver\n")  # no tab_name: the agent id
    os.utime(staff / "agent.yaml", ns=(1, 1))  # a new mtime: the manifest cache re-reads
    assert tabsymbol._session_core(session, "🎫", cfg) == "zoho-solver"


def test_a_staff_tab_is_written_whole_so_no_wait_marker_survives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """tp#1366: a staff tab is written bare (no `🔴 `); others keep the wait marker."""
    staff = tmp_path / "staff" / "zoho-solver"
    staff.mkdir(parents=True)
    (staff / "agent.yaml").write_text('name: zoho-solver\ntab_name: "zoho-agent"\n')
    roles = tmp_path / "tp" / "session-role"
    roles.mkdir(parents=True)
    (roles / "staff-sid").write_text("zoho-solver\n")
    monkeypatch.setenv("TP_STAFF_ROOT", str(tmp_path / "staff"))
    monkeypatch.setenv("TP_CACHE_DIR", str(tmp_path / "tp"))
    writes = osc_writes(monkeypatch)
    plans = []
    for sid, tty in (("staff-sid", "/dev/ttys042"), ("other", "/dev/ttys043")):
        key = f"tty-{tty[5:]}-s1-00000000"
        session = tab_session(sid, term_tty=tty, term_surface=key)
        surface.apply(key, tty, surface.Change(wait="🔴 "))  # the marker alone: no write
        plans.append(
            tabsymbol._plan(session, key, tabsymbol._session_core(session, "🟨", config.Config()))
        )
    assert not writes
    tabsymbol.apply_titles(plans)
    assert titles(writes) == ["zoho-agent", f"🔴 {LEAF}"]  # the marker in the badge slot
