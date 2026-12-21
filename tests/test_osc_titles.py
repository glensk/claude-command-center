"""tp#3467 B8: OSC 2 tab titles through one composer, keyed by the surface generation."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from titlestub import TTY, osc_writes, titles

from command_center import cli, colors, config, surface, tabrelease, tabsymbol, termopen

_START = "Mon Dec  1 10:00:00 2026"


@pytest.mark.parametrize(
    ("tty", "term_id", "leader", "start", "key"),
    [
        ("/dev/ttys004", "req-1", 0, "", "tty-ttys004-treq-1"),
        ("/dev/ttys004", "a_b.c", 0, "", "tty-ttys004-ta-b-c"),  # badge-file-safe id
        ("/dev/ttys004", "", 100, _START, "tty-ttys004-s100-"),
        ("/dev/ttys004", "", 100, "", ""),  # an unprovable generation has no key
        ("/dev/ttys004", "", 0, _START, ""),
        ("/etc/passwd", "req-1", 100, _START, ""),  # no tty device
        ("", "req-1", 0, "", ""),
    ],
)
def test_surface_key_shapes(tty: str, term_id: str, leader: int, start: str, key: str) -> None:
    got = surface.surface_key(tty, term_id, leader, start)
    assert got.startswith(key) if key else got == ""
    if key.endswith("-"):  # the leader's start time is hashed into the key
        assert len(got) == len(key) + 8


def test_a_reused_tty_starts_with_a_fresh_badge_and_the_gone_surface_is_forgotten() -> None:
    """A closed tab's tty comes back for the next tab: no stale badge, colour or title."""
    first = surface.surface_key(TTY, leader=100, leader_start=_START)
    second = surface.surface_key(TTY, leader=230, leader_start="Mon Dec  1 11:00:00 2026")
    pid_reused = surface.surface_key(TTY, leader=100, leader_start="Mon Dec  1 12:00:00 2026")
    assert len({first, second, pid_reused}) == 3
    badge = tabsymbol.assign(first, folder="/r/a")
    assert badge
    assert surface.apply(first, TTY, surface.Change(core=f"{badge} a")) == f"{badge} a"
    rgb = colors.tab_rgb_dir()
    rgb.mkdir(parents=True)
    (rgb / tabsymbol.slug(first)).write_text("1,2,3", encoding="utf-8")
    assert tabsymbol.read(second) is None and surface.load(second) == surface.TitleState()
    removed = tabrelease.forget_surface(first)
    assert len(removed) == 4  # badge, its .dir sidecar, the colour, the title state
    assert tabsymbol.read(first) is None and surface.load(first) == surface.TitleState()
    assert not list(rgb.iterdir())
    assert tabsymbol.assign(second, folder="/r/a") == badge  # the freed slot is reused


def test_a_wait_marker_racing_set_aim_keeps_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait marker set while `ccc set-aim` writes waits for it, then composes both."""
    key = "tty-ttys041-treq-race"
    writes: list[str] = []
    racer: list[threading.Thread] = []
    shown: list[str | None] = []

    def set_wait() -> None:
        shown.append(surface.apply(key, TTY, surface.Change(wait="🔴 ")))

    def write(_tty: str, payload: str) -> bool:
        writes.append(payload)
        if not racer:  # inside set-aim's write: the hook fires now
            racer.append(threading.Thread(target=set_wait))
            racer[0].start()
            racer[0].join(0.2)
            assert racer[0].is_alive()  # blocked on the title lock until set-aim is done
        return True

    monkeypatch.setattr(surface, "_write_tty", write)
    assert surface.apply(key, TTY, surface.Change(core="🟨 new aim"), force=True) == "🟨 new aim"
    racer[0].join(5)
    assert not racer[0].is_alive()
    assert shown == ["🔴 new aim"]
    assert titles([(TTY, payload) for payload in writes]) == ["🟨 new aim", "🔴 new aim"]
    assert surface.load(key).written == "🔴 new aim"


@pytest.mark.parametrize(
    ("wait", "done", "core", "bare", "title"),
    [
        ("🔴 ", "", "🟨 x", False, "🔴 x"),  # a palette badge gives up its slot
        ("", "✅ ", "🟨 x", False, "✅ x"),
        ("", "✅ ", " x", False, "✅ x"),  # a badge-less core: no double space
        ("", "✅ ", "📧 x", False, "✅ 📧 x"),  # not a palette badge: kept whole
        ("", "✅ ", "🟨 x", True, "🟨 x"),  # a bare (staff) core is never marked
        ("", "", "🟨 x", False, "🟨 x"),  # no marker: the badge stays
    ],
)
def test_marker_takes_the_badge_slot(
    wait: str, done: str, core: str, bare: bool, title: str
) -> None:
    """tp#3593: a tab title starts with ONE symbol, the marker in place of the badge."""
    assert surface.compose(wait, core, bare=bare, done=done) == title


def test_a_title_cannot_carry_control_characters() -> None:
    assert surface.clean_title("🟨 a\x1b]2;evil\x07b\x9c\x7f\n") == "🟨 a]2;evilb"
    assert surface.compose("🔴 ", "🟨 x\x07") == "🔴 x"  # the marker takes the badge slot
    assert surface.compose("🔴 ", "zoho-agent", bare=True) == "zoho-agent"
    assert surface.compose("🔴 ", "") == ""
    assert surface.osc_title("a\x07b") == "\x1b]2;ab\x07"
    assert surface.osc_title("t", "iterm") == "\x1b]2;t\x07\x1b]1;t\x07"  # + the tab label


def test_an_unchanged_title_is_not_rewritten_unless_forced_and_a_guard_vetoes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = osc_writes(monkeypatch)
    key, change = "tty-ttys041-tk", surface.Change(core="🟨 x")
    assert surface.apply(key, TTY, change) == "🟨 x"
    assert surface.apply(key, TTY, change) == "🟨 x"  # still shown, not written again
    assert len(writes) == 1
    assert surface.apply(key, TTY, change, force=True) == "🟨 x"
    assert len(writes) == 2
    assert surface.apply(key, TTY, surface.Change(core="🟨 y"), guard=lambda: False) is None
    assert len(writes) == 2 and surface.load(key).written == "🟨 x"
    assert surface.apply("", TTY, change) is None  # nothing to key on


@pytest.mark.real_title_writer
def test_the_real_writer_puts_osc_2_on_the_tty(tmp_path: Path) -> None:
    master, slave = os.openpty()
    try:
        device = os.ttyname(slave)
        assert surface.write_title(device, "🟨 ship\x07it")
        got = os.read(master, 1024)
    finally:
        os.close(master)
        os.close(slave)
    assert got == "\033]2;🟨 shipit\007".encode()
    target = tmp_path / "not-a-tty"
    assert not surface.write_title(str(target), "x")
    assert not target.exists()


@pytest.mark.parametrize("launcher", ["term-open", "ghostty"])
def test_the_status_colour_goes_only_through_term_open(
    monkeypatch: pytest.MonkeyPatch, launcher: str
) -> None:
    """Only `launcher = "term-open"` colours a tab; its exit 3 (no colour path) is ignored."""
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher=launcher))
    calls: list[tuple[str, str, list[str]]] = []
    replies = [
        termopen.classify_drive(3, "", ""),
        termopen.classify_drive(0, '{"outcome": "ok"}', ""),
    ]

    def drive(verb: str, tty: str, _backend: str, extra: list[str]) -> termopen.DriveResult:
        calls.append((verb, tty, list(extra)))
        return replies.pop(0)

    monkeypatch.setattr(termopen, "drive", drive)
    key = "tty-ttys041-tc"
    got = [surface.set_status_color(key, TTY, "waiting") for _ in range(3)]
    if launcher != "term-open":
        assert got == [False, False, False] and not calls
        return
    assert got == [False, True, False]  # refused, coloured, unchanged (no launcher run)
    assert calls == [("color", TTY, ["waiting"])] * 2
    assert surface.load(key).color == "waiting"


def test_tab_symbol_wait_flag_marks_the_named_tty(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc tab-symbol -W on|off -T <tty>`: the hooks' wait marker goes through the composer."""
    monkeypatch.delenv("CLAUDE_WAIT_MARKER", raising=False)
    monkeypatch.setattr(surface, "tty_leader", lambda _tty: 100)
    monkeypatch.setattr(surface, "_pid_start", lambda _pid: _START)
    monkeypatch.setattr(surface, "_ancestor_ttys", lambda: {"ttys041"})  # a hook in the tab
    writes = osc_writes(monkeypatch)
    key = surface.surface_key(TTY, leader=100, leader_start=_START)
    surface.apply(key, TTY, surface.Change(core="🟨 repo"))
    assert cli.main(["tab-symbol", "-W", "on", "-T", TTY]) == 0
    assert cli.main(["tab-symbol", "-W", "off", "-T", TTY]) == 0
    assert capsys.readouterr().out.splitlines() == ["🔴 repo", "🟨 repo"]
    assert titles(writes) == ["🟨 repo", "🔴 repo", "🟨 repo"]
    assert cli.main(["tab-symbol", "-k", "-T", TTY]) == 0
    assert capsys.readouterr().out.strip() == key


def test_the_done_marker_survives_a_recompose_and_excludes_the_wait_marker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc tab-symbol -D on|off`: the done marker is composer state (a later core write
    keeps it), and the wait and done markers clear each other, the wait marker winning."""
    monkeypatch.delenv("CLAUDE_WAIT_MARKER", raising=False)
    monkeypatch.setattr(surface, "tty_leader", lambda _tty: 100)
    monkeypatch.setattr(surface, "_pid_start", lambda _pid: _START)
    monkeypatch.setattr(surface, "_ancestor_ttys", lambda: {"ttys041"})  # a hook in the tab
    writes = osc_writes(monkeypatch)
    key = surface.surface_key(TTY, leader=100, leader_start=_START)
    surface.apply(key, TTY, surface.Change(core="🟨 repo"))
    assert cli.main(["tab-symbol", "-D", "on", "-T", TTY]) == 0
    surface.apply(key, TTY, surface.Change(core="🟨 new aim"))  # e.g. `ccc set-aim`
    assert cli.main(["tab-symbol", "-W", "on", "-T", TTY]) == 0  # wait clears done
    assert cli.main(["tab-symbol", "-D", "off", "-T", TTY]) == 0  # leaves the wait marker
    assert cli.main(["tab-symbol", "-D", "on", "-W", "on", "-T", TTY]) == 0  # wait wins
    assert cli.main(["tab-symbol", "-W", "off", "-T", TTY]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "✅ repo",
        "🔴 new aim",
        "🔴 new aim",
        "🔴 new aim",
        "🟨 new aim",
    ]
    assert titles(writes) == [
        "🟨 repo",
        "✅ repo",
        "✅ new aim",
        "🔴 new aim",
        "🟨 new aim",
    ]
    assert surface.load(key).done == ""


def test_tab_symbol_on_another_tab_uses_that_tabs_key_never_the_callers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`ccc tab-symbol -T <tty>` from a process in ANOTHER tab: the key is the one the
    named tab stored, never one built from the caller's own $TERM_OPEN_ID (tp#3593)."""
    monkeypatch.setenv("TERM_OPEN_ID", "caller-id")
    monkeypatch.setattr(surface, "own_tty", lambda: "/dev/ttys099")
    monkeypatch.setattr(surface, "_ancestor_ttys", lambda: {"ttys099"})
    monkeypatch.setattr(surface, "read_procs", lambda: {7: ("ttys041", _START)})
    writes = osc_writes(monkeypatch)
    target = "tty-ttys041-ttarget-id"
    assert cli.main(["tab-symbol", "-k", "-T", TTY]) == 1  # nothing stored: an error
    out = capsys.readouterr()
    assert out.out == "" and "no tab key" in out.err
    badge = tabsymbol.assign(target, folder="/r/repo")
    surface.apply(target, TTY, surface.Change(core=f"{badge} repo"))
    assert cli.main(["tab-symbol", "-k", "-T", TTY]) == 0
    assert cli.main(["tab-symbol", "-r", "-T", TTY]) == 0
    assert cli.main(["tab-symbol", "-D", "on", "-T", TTY]) == 0
    assert capsys.readouterr().out.splitlines() == [target, badge, "✅ repo"]
    assert titles(writes)[-1] == "✅ repo"
    assert surface.load(target).done == tabsymbol.DONE_MARKER
    assert not list(surface.title_dir().glob("*caller-id*"))
    # A hook whose claude ancestor runs on the tab inherited its id: that builds the key.
    monkeypatch.setattr(surface, "_ancestor_ttys", lambda: {"ttys041"})
    assert surface.key_for_tty(TTY) == "tty-ttys041-tcaller-id"


def test_stored_key_prefers_the_live_badge_claim_of_the_named_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """:func:`surface.stored_key`: a closed generation is skipped, a badge claim beats a
    bare title state, and another tty's claim never matches."""
    procs = {100: ("ttys041", "Mon Dec  1 09:00:00 2026")}  # pid 100 restarted: s100 gone
    monkeypatch.setattr(surface, "read_procs", lambda: procs)
    gone = surface.surface_key(TTY, leader=100, leader_start=_START)
    tabsymbol.assign(gone, folder="/r/a")
    tabsymbol.assign("tty-ttys0411-tother", folder="/r/b")
    assert surface.stored_key(TTY) == ""
    surface.apply("tty-ttys041-ttitle-only", TTY, surface.Change(core="x"))
    assert surface.stored_key(TTY) == "tty-ttys041-ttitle-only"
    tabsymbol.assign("tty-ttys041-tclaimed", folder="/r/c")
    assert surface.stored_key(TTY) == "tty-ttys041-tclaimed"


def test_an_inherited_badge_retitles_a_waiting_tab_once_and_rejects_a_stale_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successor's tab switches once to the predecessor's badge, keeps its wait marker,
    and a title planned against the claim before the switch can no longer overwrite it."""
    from titlestub import hold, inherits, tab_row

    from command_center.badge_inherit import stage_badge_inherit
    from command_center.store import Store

    monkeypatch.setattr(config, "load_config", config.Config)
    key = "tty-ttys041-tsucc"
    with Store() as store:
        for sid in ("pred", "succ"):
            store.ensure(sid, cwd="/r/repo")
        # the predecessor's tab is closed: only its badge history is left
        store.update_fields("pred", tab_badge="🟪", tab_badge_gen="tty-ttys040-tpred")
        tab_row(store, "succ", key)
        hold(key, "🔺")  # the successor's provisional badge
        surface.apply(key, TTY, surface.Change(wait="🔴 "))
        stale_rev = surface.load(key).rev
        stale = surface.Change(core="🔺 repo", rev=stale_rev)
        assert stage_badge_inherit(store.conn, "succ", "op-1", "pred", 1)
        store.conn.commit()
        writes = osc_writes(monkeypatch, verified=False)  # the predecessor's tab is gone
        succ = store.get("succ")
        assert succ is not None
        assert tabsymbol.apply_inherit(store, succ) == "applied"
        assert tabsymbol.apply_inherit(store, succ) is None  # applied once
        assert inherits(store, "succ") == [("applied", key)]
    assert tabsymbol.read(key) == "🟪"
    assert titles(writes) == []  # the guard vetoed the write: the core is kept for later
    core = tabsymbol.title_core("🟪", "/r/repo")
    assert surface.load(key).core == core and surface.load(key).rev == stale_rev + 1
    assert surface.apply(key, TTY, stale) is None  # planned before the switch: rejected
    assert surface.load(key).core == core
    writes = osc_writes(monkeypatch)
    # the wait marker takes the new badge's slot (tp#3593); the core keeps the badge
    marked = f"🔴 {core.removeprefix('🟪 ')}"
    assert surface.apply(key, TTY, surface.Change(), force=True) == marked
    assert titles(writes)[-1] == marked
