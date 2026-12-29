"""``ccc sessions -j``: the §6 envelope over both accounts, with S-IDENT tab validation."""

from __future__ import annotations

import functools
import json
import math
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from command_center import bridge_cli, bridge_inspect, bridge_target, cli, tab_titles
from command_center.adapters import claude as claude_adapter
from command_center.adapters import claude_agents
from command_center.adapters.claude_agents import AgentEntry
from command_center.models import LiveSession
from command_center.store import Store
from command_center.tab_titles import ItermPane, read_panes

PRIV = "/home/u/.claude"
WORK = "/home/u/.claude-work"


@dataclass
class PsRow:
    ppid: int
    tty: str
    stat: str = "S+"
    command: str = "claude"


class FakeAdapter:
    def __init__(
        self, lives: list[LiveSession], transcripts: dict[str, Path] | None = None
    ) -> None:
        self.lives = lives
        self.transcripts = transcripts or {}

    def discover(self) -> list[LiveSession]:
        return self.lives

    def transcript_path(
        self, cwd: str, session_id: str, config_dir: str | None = None
    ) -> Path | None:
        del cwd, config_dir
        return self.transcripts.get(session_id)


def _live(sid: str, pid: int, config_dir: str = PRIV, **kw: Any) -> LiveSession:
    base: dict[str, Any] = {
        "pid": pid,
        "session_id": sid,
        "cwd": "/r/voice",
        "alive": True,
        "config_dir": config_dir,
        "raw_status": "idle",
        "status_updated_at": 1_791_000_000_000,
    }
    base.update(kw)
    return LiveSession(**base)


@pytest.fixture(name="store")
def store_fixture(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "s.db")
    yield s
    s.close()


def _collect(
    store: Store,
    lives: list[LiveSession],
    ps: dict[int, PsRow],
    panes: list[ItermPane] | None,
    agents: list[AgentEntry] | None = None,
    *,
    subagents_reader: Any = None,
) -> list[dict[str, Any]]:
    labels = {PRIV: "private", WORK: "work"}
    return bridge_cli.collect_sessions(
        adapter=FakeAdapter(lives),  # type: ignore[arg-type]
        store=store,
        panes_reader=lambda: panes,
        ps_reader=lambda: ps,
        account_label=lambda cd: labels.get(cd, cd),
        agents_reader=lambda: list(agents or []),
        subagents_reader=subagents_reader,
    )


def test_both_accounts_kinds_status_and_names(store: Store) -> None:
    store.ensure("a1", cwd="/r/voice")
    store.set_aim("a1", "parser")
    store.update_fields("a1", short_aim="the parser", iterm_session_id="w0t0p0:UA")
    store.ensure("b2", cwd="/r/voice")
    lives = [
        _live("a1", 11),
        _live("b2", 22, WORK, kind="bg", raw_status="busy"),
        _live("c3", 33, raw_status="compacting"),  # unknown word, no ccc row: no name
    ]
    ps = {11: PsRow(1, "ttys001"), 22: PsRow(1, "??"), 33: PsRow(1, "ttys009")}
    panes = [ItermPane("UA", "/dev/ttys001", "x")]
    out = {e["session_id"]: e for e in _collect(store, lives, ps, panes)}
    assert out["a1"]["account"] == "private" and out["a1"]["kind"] == "interactive"
    assert out["a1"]["name"] is None and out["a1"]["name_origin"] is None  # ccc names none
    assert out["a1"]["aim_short"] == "the parser"
    assert out["a1"]["status_at"] == "2026-10-03T04:00:00Z"
    assert out["a1"]["tab"] == {"iterm_session_id": "w0t0p0:UA", "validated": True}
    assert out["b2"]["account"] == "work" and out["b2"]["kind"] == "background"
    assert out["b2"]["status"] == "busy" and out["b2"]["tab"]["validated"] is False
    assert out["c3"]["status"] == "unknown" and out["c3"]["name"] is None
    assert set(out["a1"]) == {
        "session_id",
        "name",
        "name_origin",
        "account",
        "account_conflict",
        "launch_profile",
        "pid",
        "kind",
        "status",
        "raw_status",
        "status_at",
        "aim_short",
        "done",
        "display_name",
        "staff_agent",
        "tab",
        "thread_id",
        "peer_name",
        "user_aim",
        "aims_n",
        "user_aim_by",
        "user_aim_tier",
        "user_aim_at",
        "attached",
        "can_input",
        "can_close",
    }
    assert out["a1"]["display_name"] == "parser" and out["a1"]["staff_agent"] is None
    assert out["b2"]["display_name"] is None  # no AIM, no hand-set name
    assert out["c3"]["display_name"] is None


def test_display_name_is_the_staff_agent_name_or_the_aim(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1366: a staff session is named after its agent (tab_name), any other by its AIM."""
    staff = tmp_path / "staff" / "zoho-solver"
    staff.mkdir(parents=True)
    (staff / "agent.yaml").write_text('name: zoho-solver\ntab_name: "zoho-agent"\n')
    roles = tmp_path / "tp" / "session-role"
    roles.mkdir(parents=True)
    (roles / "z1").write_text("zoho-solver\n")
    monkeypatch.setenv("TP_STAFF_ROOT", str(tmp_path / "staff"))
    monkeypatch.setenv("TP_CACHE_DIR", str(tmp_path / "tp"))
    store.ensure("z1", cwd="/r/voice")
    store.set_aim("z1", "answer tickets: tp#1236")
    store.ensure("d1", cwd="/r/voice")
    store.set_aim("d1", "fix decide: tp#1363, #1364")
    out = {
        e["session_id"]: e for e in _collect(store, [_live("z1", 11), _live("d1", 22)], {}, None)
    }
    assert (out["z1"]["display_name"], out["z1"]["staff_agent"]) == ("zoho-agent", "zoho-solver")
    assert (out["d1"]["display_name"], out["d1"]["staff_agent"]) == (
        "fix decide: tp#1363, #1364",
        None,
    )


def test_sdk_cli_and_dead_entries_are_excluded(store: Store) -> None:
    lives = [
        _live("h1", 1, entrypoint="sdk-cli"),
        _live("d1", 2, alive=False),
        _live("dm", 4, kind="daemon"),  # Claude Code's bg supervisor, not a session
        _live("dw", 5, kind="daemon-worker"),
        _live("ok", 3),
    ]
    assert [e["session_id"] for e in _collect(store, lives, {}, [])] == ["ok"]


# --------------------------------------------------------------------------- D4 background
@pytest.mark.parametrize("state", ["done", "blocked", "working", "failed", "stopped"])
def test_roster_only_background_job_is_not_listed(store: Store, state: str) -> None:
    """tp#1857: a ``claude --bg`` job with no worker (no registry entry, pid None) — only the
    CLI roster still has it, e.g. a June job left ``blocked`` — is not live: not listed."""
    job = AgentEntry(
        config_dir=PRIV,
        session_id="e38e3586-23f9",
        kind="background",
        cwd="/r/voice",
        name="claude agents explanation",
        state=state,
        started_at=1_782_133_793_580,
    )
    lives = [_live("a1", 11), _live("b2", 22, kind="bg")]  # b2: the roster is asked
    entries = _collect(store, lives, {}, [], [job])
    assert [e["session_id"] for e in entries] == ["a1", "b2"]
    assert store.get("e38e3586-23f9") is None  # listing creates no ccc row for it either


def test_sessions_and_inspect_share_one_liveness_rule(store: Store, tmp_path: Path) -> None:
    """tp#1857: every listed session is one ``ccc inspect`` calls live, and the roster-only
    ghost it calls not live is not listed; a running background job (worker in the
    registry) is listed and live."""
    ghost = AgentEntry(config_dir=PRIV, session_id="ghost", kind="background", state="done")
    running = AgentEntry(
        config_dir=PRIV, session_id="bg2", kind="background", pid=22, status="busy", state="working"
    )
    lives = [_live("a1", 11), _live("bg2", 22, kind="bg", raw_status="busy")]
    entries = _collect(store, lives, {}, [], [ghost, running])
    listed = {e["session_id"]: e for e in entries}
    assert set(listed) == {"a1", "bg2"}
    assert listed["bg2"]["kind"] == "background" and listed["bg2"]["pid"] == 22
    assert listed["bg2"]["status"] == "busy"

    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    db = tmp_path / "inspect.db"
    with Store(db) as seed:
        for sid in ("a1", "bg2", "ghost"):
            seed.ensure(sid, cwd="/r/voice")
    deps = bridge_target.BridgeDeps(
        discover=lambda: lives,
        agents=lambda: [ghost, running],
        transcript=lambda _cwd, _sid, _cfg: transcript,
        store=lambda: Store(db),
    )
    live = {
        sid: bridge_inspect.run_inspect(deps, sid, use_llm=False)["live"]
        for sid in ("a1", "bg2", "ghost")
    }
    assert live == {"a1": True, "bg2": True, "ghost": False}
    assert {sid for sid, on in live.items() if on} == set(listed)


@pytest.mark.parametrize(
    ("state", "status"),
    [("working", "busy"), ("blocked", "blocked"), ("failed", "blocked"), ("done", "idle")],
)
def test_background_state_maps_to_status(store: Store, state: str, status: str) -> None:
    job = AgentEntry(config_dir=WORK, session_id="bg1", kind="background", pid=7, state=state)
    entries = _collect(store, [_live("bg1", 7, WORK, kind="bg")], {}, [], [job])
    assert [(e["status"], e["account"]) for e in entries] == [(status, "work")]


def test_background_registry_entry_gets_no_tab_and_its_state(store: Store) -> None:
    """A bg job whose worker runs is in the registry too; still no tab, status from state."""
    store.ensure("b2", cwd="/r/voice")
    store.update_fields("b2", iterm_session_id="w0t0p0:UA")
    job = AgentEntry(
        config_dir=PRIV, session_id="b2", kind="background", pid=22, status="idle", state="working"
    )
    lives = [_live("b2", 22, kind="bg", raw_status="idle")]
    panes = [ItermPane("UA", "/dev/ttys001", "x")]
    entries = _collect(store, lives, {22: PsRow(1, "ttys001")}, panes, [job])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["kind"] == "background" and entry["status"] == "busy" and entry["pid"] == 22
    assert entry["tab"] == {"iterm_session_id": None, "validated": False}


# --------------------------------------------------------------------------- status mapping
@pytest.mark.parametrize(
    ("raw", "status"),
    [("busy", "busy"), ("shell", "busy"), ("idle", "idle"), ("waiting", "waiting")],
)
def test_registry_status_maps_to_the_contract(store: Store, raw: str, status: str) -> None:
    entries = _collect(store, [_live("a1", 11, raw_status=raw)], {}, [])
    assert [e["status"] for e in entries] == [status]


def test_the_cli_view_wins_over_the_registry(store: Store) -> None:
    """``claude agents`` is the CLI's own view: it decides when both report a status."""
    agent = AgentEntry(config_dir=PRIV, session_id="a1", kind="interactive", pid=11, status="busy")
    stale = AgentEntry(config_dir=WORK, session_id="a2", kind="interactive", status="busy")
    lives = [_live("a1", 11, raw_status="idle"), _live("a2", 12, raw_status="idle")]
    lives.append(_live("b3", 13, kind="bg"))  # the roster is asked
    out = {e["session_id"]: e for e in _collect(store, lives, {}, [], [agent, stale])}
    assert out["a1"]["status"] == "busy"
    assert out["a2"]["status"] == "idle"  # another account's roster entry is not this one


# --------------------------------------------------------------------------- roster on doubt
_GONE = object()  # this key is not in the registry file


def _count_roster(monkeypatch: pytest.MonkeyPatch, roster: list[AgentEntry]) -> list[int]:
    """Let the listing's default roster reader answer *roster*; one item per question."""
    asked: list[int] = []

    def read() -> list[AgentEntry]:
        asked.append(1)
        return roster

    monkeypatch.setattr(claude_agents, "list_account_agents", read)
    return asked


@pytest.mark.parametrize(
    ("files", "asked"),
    [
        pytest.param([{"status": "idle"}], False, id="idle"),
        pytest.param([{"status": "busy"}], False, id="busy"),
        pytest.param([{"status": "shell"}], False, id="shell"),
        pytest.param([{"status": "waiting"}], False, id="waiting"),
        pytest.param([{"status": "compacting"}], True, id="new-word"),
        pytest.param([{"status": "blocked"}], True, id="known-word-never-compared"),
        pytest.param([{"status": "Waiting"}], True, id="other-spelling"),
        pytest.param([{"status": ""}], True, id="empty-word"),
        pytest.param([{"status": None}], True, id="null-word"),
        pytest.param([{"status": ["idle"]}], True, id="word-is-no-text"),
        pytest.param([{"status": _GONE}], True, id="missing-word"),
        pytest.param([{"kind": "bg"}], True, id="background"),
        pytest.param([{"kind": "fleet"}], True, id="fleet"),
        pytest.param([{"kind": _GONE}], True, id="missing-kind"),
        pytest.param([{}, {"home": "work"}], True, id="account-conflict"),
        pytest.param([{}, {}], True, id="two-processes-one-account"),
        pytest.param([{"kind": "daemon", "status": "new"}], False, id="kind-not-listed"),
        pytest.param([{"pid": 0, "status": "new"}], False, id="not-alive"),
        pytest.param([{"entrypoint": "sdk-cli", "status": "new"}], False, id="headless"),
        pytest.param([{}, {"pid": 0, "home": "work"}], False, id="left-over-file"),
    ],
)
def test_roster_is_asked_only_when_it_can_add_something(
    store: Store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: list[dict[str, Any]],
    asked: bool,
) -> None:
    """A word, kind or owner the registry does not settle must never pass for its default.

    Real registry files through the real adapter: the reader puts ``idle`` where a file has
    no ``status``, which would hide a waiting session. An ordinary idle session is always
    there too: one doubtful entry among settled ones is enough.
    """
    homes = {"private": tmp_path / "private", "work": tmp_path / "work"}
    for home in homes.values():
        (home / "sessions").mkdir(parents=True)
    base = {"cwd": "/r", "kind": "interactive", "entrypoint": "cli", "status": "idle"}
    entries = [{"sessionId": "plain"}, *({"sessionId": "x1", **extra} for extra in files)]
    for n, extra in enumerate(entries):
        doc = {**base, "pid": os.getpid(), "updatedAt": n, **extra}
        folder = homes[doc.pop("home", "private")] / "sessions"
        doc = {key: value for key, value in doc.items() if value is not _GONE}
        (folder / f"{n}.json").write_text(json.dumps(doc), encoding="utf-8")
    adapter = claude_adapter.ClaudeAdapter(homes["private"])
    adapter.homes = homes
    waits = AgentEntry(
        config_dir=str(homes["private"]), session_id="x1", kind="interactive", status="waiting"
    )
    calls = _count_roster(monkeypatch, [waits])
    rows = bridge_cli.collect_sessions(
        adapter=adapter, store=store, panes_reader=lambda: [], ps_reader=lambda: {}
    )
    status = {row["session_id"]: row["status"] for row in rows}
    assert status["plain"] == "idle"
    assert len(calls) == int(asked)
    if asked:
        assert status["x1"] == "waiting"  # the doubtful session shows the CLI's answer


@pytest.mark.parametrize(
    ("raw", "turn", "cli_word", "status"),
    [
        ("idle", None, "idle", "idle"),
        ("busy", None, "busy", "busy"),
        ("waiting", None, "waiting", "waiting"),
        ("shell", False, "busy", "idle"),  # the turn ended, a background shell lives on
        ("shell", True, "busy", "busy"),
    ],
)
def test_listing_without_roster_equals_listing_with_it(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    turn: bool | None,
    cli_word: str,
    status: str,
) -> None:
    """Whole rows, not only the status: skipping the question must change no field."""
    monkeypatch.setattr(claude_adapter, "transcript_turn_in_flight", lambda _path: turn)
    adapter = FakeAdapter([_live("a1", 11, raw_status=raw)], {"a1": Path("/t.jsonl")})
    agent = AgentEntry(
        config_dir=PRIV, session_id="a1", kind="interactive", pid=11, status=cli_word
    )
    calls = _count_roster(monkeypatch, [agent])

    def rows() -> list[dict[str, Any]]:
        return bridge_cli.collect_sessions(
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            panes_reader=lambda: [ItermPane("UA", "/dev/ttys001", "x")],
            ps_reader=lambda: {11: PsRow(1, "ttys001")},
        )

    without = rows()
    assert not calls
    monkeypatch.setattr(claude_agents, "roster_needed", lambda _lives: True)
    assert rows() == without and len(calls) == 1
    assert [(e["status"], e["raw_status"]) for e in without] == [(status, raw)]


def test_disagreeing_roster_still_wins_when_asked(store: Store) -> None:
    """One doubtful entry brings the CLI's word for every session, the settled ones too."""
    lives = [_live("new", 11, raw_status="paused"), _live("old", 12, raw_status="idle")]
    roster = [
        AgentEntry(config_dir=PRIV, session_id=sid, kind="interactive", status="waiting")
        for sid in ("new", "old")
    ]
    out = {e["session_id"]: e for e in _collect(store, lives, {}, [], roster)}
    assert {sid: e["status"] for sid, e in out.items()} == {"new": "waiting", "old": "waiting"}
    out = {e["session_id"]: e for e in _collect(store, lives, {}, [], [])}
    assert out["new"]["status"] == "unknown"  # no answer: the new word is never guessed at


def test_status_tables_cover_claude_code_2_1_295() -> None:
    assert {claude_agents.contract_status(s) for s in ("busy", "shell")} == {"busy"}
    assert claude_agents.contract_status("idle") == "idle"
    assert claude_agents.contract_status("waiting") == "waiting"
    assert claude_agents.contract_status("compacting") == "unknown"
    assert claude_agents.contract_status(None) == "unknown"
    assert claude_agents.background_status("stopped") == "idle"
    assert claude_agents.background_status("", "shell") == "busy"  # no state: registry word
    assert claude_agents.background_status("brand-new") == "unknown"


# --------------------------------------------------------------------------- roster reader
def test_list_agents_asks_every_account_and_survives_failures() -> None:
    priv = json.dumps(
        [
            {"id": "e38e", "cwd": "/u", "kind": "background", "startedAt": 5,
             "sessionId": "bg-1", "name": "explain", "state": "blocked"},
            {"pid": 7, "kind": "interactive", "startedAt": 6, "sessionId": "it-1",
             "status": "busy", "waitingFor": "input needed"},
            {"kind": "interactive", "pid": 8},  # no sessionId: skipped
        ]
    )  # fmt: skip
    outputs = {PRIV: priv, WORK: "not json", "/broken": ""}
    got = claude_agents.list_agents([PRIV, WORK, "/broken"], runner=outputs.__getitem__)
    assert [(a.config_dir, a.session_id, a.kind) for a in got] == [
        (PRIV, "bg-1", "background"),
        (PRIV, "it-1", "interactive"),
    ]
    bg, it = got
    assert bg.pid == 0 and bg.state == "blocked" and bg.name == "explain" and bg.background
    assert it.pid == 7 and it.status == "busy" and not it.background
    assert claude_agents.list_agents([]) == []


def test_validated_false_when_the_stored_tab_has_another_tty(store: Store) -> None:
    store.ensure("a1", cwd="/r")
    store.update_fields("a1", iterm_session_id="w0t0p0:UA")
    ps = {11: PsRow(1, "ttys001")}
    panes = [ItermPane("UA", "/dev/ttys005", "x"), ItermPane("UB", "/dev/ttys006", "y")]
    entries = _collect(store, [_live("a1", 11)], ps, panes)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["tab"] == {"iterm_session_id": "w0t0p0:UA", "validated": False}


def test_tty_fallback_resolves_a_missing_or_wrong_tab(store: Store) -> None:
    store.ensure("a1", cwd="/r")  # no stored tab id at all
    store.ensure("b2", cwd="/r")
    store.update_fields("b2", iterm_session_id="w0t0p0:GONE")  # stale id
    ps = {11: PsRow(1, "ttys001"), 22: PsRow(1, "/dev/ttys002")}
    panes = [ItermPane("UA", "/dev/ttys001", "x"), ItermPane("UB", "/dev/ttys002", "y")]
    out = {
        e["session_id"]: e["tab"]
        for e in _collect(store, [_live("a1", 11), _live("b2", 22)], ps, panes)
    }
    assert out["a1"] == {"iterm_session_id": "UA", "validated": True}
    assert out["b2"] == {"iterm_session_id": "UB", "validated": True}


def test_iterm_unreadable_reports_unvalidated(store: Store) -> None:
    store.ensure("a1", cwd="/r")
    store.update_fields("a1", iterm_session_id="w0t0p0:UA")
    entries = _collect(store, [_live("a1", 11)], {11: PsRow(1, "ttys001")}, None)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["tab"] == {"iterm_session_id": "w0t0p0:UA", "validated": False}


def test_account_conflict_is_flagged(store: Store) -> None:
    entries = _collect(store, [_live("a1", 11, "", conflict=True)], {}, [])
    assert len(entries) == 1
    entry = entries[0]
    assert entry["account_conflict"] is True and entry["account"] is None


# --------------------------------------------------------------------------- terminal checks
class _Programs:
    """``subprocess.run`` for the listing's own programs: *answers* by program name.

    An answer is ``(exit code, stdout, stderr)`` or an exception to raise.
    """

    def __init__(self, answers: dict[str, tuple[int, str, str] | Exception]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        answer = self.answers[argv[0]]
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, *answer)

    def of(self, program: str) -> list[list[str]]:
        return [argv for argv in self.calls if argv[0] == program]


def _listed(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    lives: list[LiveSession],
    answers: dict[str, tuple[int, str, str] | Exception],
) -> tuple[list[dict[str, Any]], _Programs]:
    """The listing through its real ``ps`` / iTerm readers over the faked programs."""
    programs = _Programs(answers)
    monkeypatch.setattr(subprocess, "run", programs)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(tab_titles, "read_panes", read_panes)  # conftest stubs it
    entries = bridge_cli.collect_sessions(
        adapter=FakeAdapter(lives),  # type: ignore[arg-type]
        store=store,
        account_label=lambda cd: cd,
        agents_reader=lambda: [],
    )
    return entries, programs


_NO_ITERM = (1, "", "")
_TIMEOUT = subprocess.TimeoutExpired("x", 1.0)


def _pane(uuid: str, tty: str) -> str:
    return f"{uuid}\x1f{tty}\x1ftitle\x1e"


@pytest.mark.parametrize(
    ("ps", "validated", "timed_out"),
    [
        ((0, "11 1 ttys001 S+ claude\n22 1 ttys002 S+ claude\n", ""), ["a1", "b2"], False),
        ((1, "22 1 ttys002 S+ claude\n", ""), ["b2"], False),  # pid 11 ended meanwhile
        ((1, "", ""), [], False),  # all gone
        ((2, "22 1 ttys002 S+ claude\n", ""), [], False),  # a real failure
        (_TIMEOUT, [], True),
        (OSError("no ps"), [], False),
    ],
)
def test_ps_asks_only_the_registry_pids(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    ps: tuple[int, str, str] | Exception,
    validated: list[str],
    timed_out: bool,
) -> None:
    """One ended pid must not cost the other sessions their tab (``ps -p`` exits 1)."""
    from command_center import snapshot

    panes = _pane("UA", "/dev/ttys001") + _pane("UB", "/dev/ttys002")
    lives = [_live("b2", 22), _live("a1", 11), _live("c3", 0)]
    answers = {"ps": ps, "pgrep": (0, "5\n", ""), "osascript": (0, panes, "")}
    entries, programs = _listed(store, monkeypatch, lives, answers)
    assert [e["session_id"] for e in entries] == ["a1", "b2", "c3"]
    assert [e["session_id"] for e in entries if e["tab"]["validated"]] == validated
    assert [argv[-2:] for argv in programs.of("ps")] == [["-p", "11,22"]]
    table = snapshot.read_ps_pids([22, 11])
    assert snapshot.ps_failed(table) is not bool(validated)
    assert snapshot.ps_timed_out(table) is timed_out


@pytest.mark.parametrize(
    ("pgrep", "asked"),
    [
        (_NO_ITERM, False),
        ((0, "5\n", ""), True),
        ((3, "", "pgrep: Cannot get process list"), True),
        ((1, "", "sysmon request failed"), True),
        (_TIMEOUT, True),
        (FileNotFoundError("pgrep"), True),
    ],
)
def test_no_osascript_without_iterm(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    pgrep: tuple[int, str, str] | Exception,
    asked: bool,
) -> None:
    """Only a sure "no iTerm" skips the question; ``-a`` finds the iTerm ccc runs in."""
    store.ensure("a1", cwd="/r")
    store.update_fields("a1", iterm_session_id="w0t0p0:UA")
    answers = {
        "ps": (0, "11 1 ttys001 S+ claude\n", ""),
        "pgrep": pgrep,
        "osascript": (0, _pane("UA", "/dev/ttys001"), ""),
    }
    entries, programs = _listed(store, monkeypatch, [_live("a1", 11)], answers)
    assert _only(entries)["tab"] == {"iterm_session_id": "w0t0p0:UA", "validated": asked}
    assert len(programs.of("osascript")) == int(asked)
    assert programs.of("pgrep") == [["pgrep", "-a", "-x", "iTerm2"]]


def test_tty_capabilities_with_the_short_table(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Ghostty / Terminal.app session keeps its capabilities without its parents' rows."""
    from command_center import snapshot

    rows = {
        "own": (11, "ghostty", "11 900 ttys001 S+ claude --resume x"),
        "reused": (12, "ghostty", "12 900 ttys002 S+ vim notes"),
        "moved": (13, "terminal", "13 900 ttys009 S+ claude"),
        "notty": (14, "ghostty", "14 900 ?? S claude"),
        "term": (15, "terminal", "15 900 ttys005 S+ claude"),
        "tmux": (16, "tmux", "16 900 ttys006 S+ claude"),
    }
    lives = [_live(sid, pid) for sid, (pid, _backend, _line) in rows.items()]
    for sid, (pid, backend, _line) in rows.items():
        store.ensure(sid, cwd="/r")
        store.update_fields(
            sid, term_backend=backend, term_pid=pid, term_tty=f"/dev/ttys{pid - 10:03d}"
        )
    lines = "".join(f"{line}\n" for _pid, _backend, line in rows.values())
    parent = "900 1 ?? Ss /Applications/Ghostty.app/Contents/MacOS/ghostty\n"
    full = bridge_cli.collect_sessions(
        adapter=FakeAdapter(lives),  # type: ignore[arg-type]
        store=store,
        panes_reader=lambda: None,
        ps_reader=lambda: snapshot.parse_ps(lines + parent),
        account_label=lambda cd: cd,
        agents_reader=lambda: [],
    )
    entries, _programs = _listed(
        store, monkeypatch, lives, {"ps": (0, lines, ""), "pgrep": _NO_ITERM}
    )
    assert entries == full  # the whole-machine table gives the same rows
    assert {e["session_id"] for e in entries if e["attached"]} == {"own", "term"}
    assert {e["session_id"] for e in entries if e["can_close"]} == {"own", "term"}


# --------------------------------------------------------------------------- subagents key
_AGENT = {
    "id": "ag1",
    "description": "build B4",
    "agent_type": "builder",
    "state": "running",
    "started_at": "2026-11-03T02:51:34Z",
    "tp_id": 42,
}
_B2 = Path(__file__).parent / "fixtures" / "session_agents" / "proj" / "sess-0002.jsonl"


class _Reader:
    """A ``subagents_reader`` stub that records its calls and answers *known*."""

    def __init__(self, known: dict[str, list[dict[str, Any]]]) -> None:
        self.known = known
        self.calls: list[tuple[Store, list[tuple[str, Path | None]]]] = []

    def __call__(
        self, store: Store, targets: list[tuple[str, Path | None]]
    ) -> dict[str, list[dict[str, Any]]]:
        self.calls.append((store, list(targets)))
        return self.known


def test_subagents_key_present_with_entries(store: Store) -> None:
    reader = _Reader({"a1": [_AGENT]})
    lives = [_live("a1", 11), _live("b2", 22, kind="bg")]
    out = {e["session_id"]: e for e in _collect(store, lives, {}, [], subagents_reader=reader)}
    assert out["a1"]["agents"] == [_AGENT]
    assert "agents" not in out["b2"]  # the reader omitted it
    assert len(reader.calls) == 1 and reader.calls[0][0] is store
    assert [sid for sid, _ in reader.calls[0][1]] == ["a1", "b2"]  # background included


def test_subagents_key_present_and_empty(store: Store) -> None:
    entries = _collect(store, [_live("a1", 11)], {}, [], subagents_reader=_Reader({"a1": []}))
    assert entries[0]["agents"] == []


def test_subagents_key_absent_when_the_reader_omits_the_sid(store: Store) -> None:
    entries = _collect(store, [_live("a1", 11)], {}, [], subagents_reader=_Reader({}))
    assert "agents" not in entries[0]


def test_subagents_key_absent_when_the_reader_raises(store: Store) -> None:
    def boom(_store: Store, _targets: list[tuple[str, Path | None]]) -> dict[str, Any]:
        raise RuntimeError("cache unreadable")

    entries = _collect(store, [_live("a1", 11), _live("b2", 22)], {}, [], subagents_reader=boom)
    assert [e["session_id"] for e in entries] == ["a1", "b2"]
    assert all("agents" not in e for e in entries)


def test_subagents_key_absent_without_a_reader(store: Store) -> None:
    """The plain-text default (``subagents_reader=None``) never adds the key."""
    entries = _collect(store, [_live("a1", 11)], {}, [])
    assert "agents" not in entries[0]


def test_subagents_key_leaves_every_other_key_unchanged(store: Store) -> None:
    store.ensure("a1", cwd="/r/voice")
    store.set_aim("a1", "parser")
    lives = [_live("a1", 11)]
    plain = _collect(store, lives, {}, [])
    with_key = _collect(store, lives, {}, [], subagents_reader=_Reader({"a1": [_AGENT]}))
    assert with_key[0].pop("agents") == [_AGENT]
    assert with_key == plain


def test_subagents_key_on_an_account_conflict_row(store: Store) -> None:
    lives = [_live("a1", 11, "", conflict=True)]
    entries = _collect(store, lives, {}, [], subagents_reader=_Reader({"a1": [_AGENT]}))
    assert entries[0]["account_conflict"] is True and entries[0]["agents"] == [_AGENT]


def test_subagents_key_with_the_real_inventory_and_an_own_store() -> None:
    """No injected store: the reader runs before ``collect_sessions`` closes its own."""
    from command_center import session_agents

    entries = bridge_cli.collect_sessions(
        adapter=FakeAdapter([_live("a1", 11)], {"a1": _B2}),  # type: ignore[arg-type]
        panes_reader=lambda: [],
        ps_reader=lambda: {},
        account_label=lambda cd: cd,
        agents_reader=lambda: [],
        # No wall-clock limit: on a busy machine the default would skip the cold read.
        subagents_reader=functools.partial(session_agents.inventory, deadline_s=math.inf),
    )
    assert [a["id"] for a in entries[0]["agents"]] == ["ag-run", "ag-nometa", "ag-nots"]
    reopened = Store()
    try:
        assert str(_B2) in reopened.get_subagent_scans([str(_B2)])
    finally:
        reopened.close()


def test_tab_lookup_prefers_the_live_pid_row(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import store as store_mod

    monkeypatch.setattr(store_mod, "pid_alive", lambda pid: pid == 42)
    store.ensure("dead", cwd="/r")
    store.update_fields("dead", iterm_session_id="w0t0p0:UA", last_seen_pid=7, last_response_at=999)
    store.ensure("live", cwd="/r")
    store.update_fields("live", iterm_session_id="w0t0p0:UA", last_seen_pid=42, last_response_at=1)
    got = store.session_for_tab_uuid("UA")
    assert got is not None and got.session_id == "live"


# --------------------------------------------------------------------------- CLI surface
@pytest.fixture(name="cli_env")
def cli_env_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[LiveSession]:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    lives = [_live("a1", 11)]
    from command_center import snapshot

    monkeypatch.setattr(claude_adapter.ClaudeAdapter, "discover", lambda self: lives)
    monkeypatch.setattr(tab_titles, "iterm_running", lambda: False)
    monkeypatch.setattr(snapshot, "read_ps_pids", lambda _pids: {})
    return lives


@pytest.mark.usefixtures("cli_env")
def test_envelope_on_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["sessions", "-j"]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["schema_version"] == 1 and out["ok"] is True and out["error"] is None
    assert [s["session_id"] for s in out["data"]["sessions"]] == ["a1"]


@pytest.mark.usefixtures("cli_env")
def test_unknown_argument_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["sessions", "-j", "--bogus"])
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["data"] is None and out["error"]["code"] == "usage"


@pytest.mark.usefixtures("cli_env")
def test_internal_error_exits_3(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(bridge_cli, "collect_sessions", boom)
    assert cli.main(["sessions", "-j"]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"]["code"] == "internal"


# ---- thread fields (tp#1989) ------------------------------------------------------


def _only(entries: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(entries) == 1
    return entries[0]


def _relayed(store: Store) -> None:
    """root → mid → leaf, accepted: the leaf repeats the carried rows ccc copies."""
    for sid in ("root", "mid", "leaf"):
        store.ensure(sid, cwd="/r/voice")
    store.set_aim("root", "first goal", set_by="launch")
    store.set_aim("root", "sharper goal: tp#7", set_by="user")
    for source, target in (("root", "mid"), ("mid", "leaf")):
        store.update_fields(target, handed_off_from=source)
        store.set_aim(target, "sharper goal: tp#7", set_by="user")
        store.carry_first_aim(target, source)
        store.record_thread(target, source)
        store.set_handoff_lineage(source, target, 1_791_000_000_000)


def test_thread_fields_of_a_relayed_session(store: Store) -> None:
    _relayed(store)
    store.update_fields("leaf", observed_runtime_name="voice-ab")
    lives = [_live("leaf", 11, name="voice-cd"), _live("root", 12)]
    out = {e["session_id"]: e for e in _collect(store, lives, {}, None)}
    assert out["leaf"]["thread_id"] == "root" and out["root"]["thread_id"] == "root"
    assert out["leaf"]["peer_name"] == "voice-cd"  # the registry's name wins
    assert out["leaf"]["user_aim"] == "sharper goal: tp#7"
    assert out["leaf"]["aims_n"] == 2  # the carried copies are not changes
    assert out["root"]["aims_n"] == 2 and out["root"]["peer_name"] is None
    lives = [_live("leaf", 11)]
    entry = _only(_collect(store, lives, {}, None))
    assert entry["peer_name"] == "voice-ab"  # else the observed one ccc stored


def test_thread_fields_are_null_safe_for_a_session_ccc_never_saw(store: Store) -> None:
    entry = _only(_collect(store, [_live("zz9", 11, name="repo-zz")], {}, None))
    assert entry["thread_id"] == "zz9" and entry["peer_name"] == "repo-zz"
    assert entry["user_aim"] is None and entry["aims_n"] == 0
    assert entry["user_aim_by"] is None and entry["user_aim_tier"] is None
    assert entry["user_aim_at"] is None


def test_a_failed_thread_read_leaves_the_fields_null(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import thread

    def boom(*_a: Any) -> Any:
        raise RuntimeError("db locked")

    monkeypatch.setattr(thread, "facts", boom)
    store.ensure("a1", cwd="/r/voice")
    entry = _only(_collect(store, [_live("a1", 11)], {}, None))
    assert entry["thread_id"] is None and entry["user_aim"] is None and entry["aims_n"] is None
    assert entry["user_aim_by"] is None and entry["user_aim_tier"] is None


# ---- hand-set AIM provenance (tp#1991) -----------------------------------------------

#: Every key ``sessions -j`` emitted before tp#1991, with its value for :func:`_golden_store`.
GOLDEN_OLD_KEYS: dict[str, Any] = {
    "session_id": "g1",
    "name": None,
    "name_origin": None,
    "display_name": "ship the thing",
    "staff_agent": None,
    "account": "private",
    "account_conflict": False,
    "launch_profile": None,
    "pid": 11,
    "kind": "interactive",
    "status": "idle",
    "raw_status": "idle",
    "status_at": "2026-10-03T04:00:00Z",
    "aim_short": "the thing",
    "done": False,
    "tab": {"iterm_session_id": "w0t0p0:UG", "validated": True},
    "thread_id": "g1",
    "peer_name": "repo-gg",
    "user_aim": "ship the thing",
    "aims_n": 1,
}


def _golden_store(store: Store) -> None:
    store.ensure("g1", cwd="/r/voice")
    store.set_aim("g1", "ship the thing", set_by="user")
    store.update_fields("g1", short_aim="the thing", iterm_session_id="w0t0p0:UG")


def test_the_old_keys_are_unchanged_and_the_new_ones_follow(store: Store) -> None:
    _golden_store(store)
    ps = {11: PsRow(1, "ttys001")}
    panes = [ItermPane("UG", "/dev/ttys001", "x")]
    entry = _only(_collect(store, [_live("g1", 11, name="repo-gg")], ps, panes))
    assert {k: entry[k] for k in GOLDEN_OLD_KEYS} == GOLDEN_OLD_KEYS
    assert set(entry) - set(GOLDEN_OLD_KEYS) == {
        "user_aim_by",
        "user_aim_tier",
        "user_aim_at",
        "attached",
        "can_input",
        "can_close",
    }
    assert entry["attached"] and entry["can_input"] and entry["can_close"]  # validated iTerm
    assert entry["user_aim_by"] == "user" and entry["user_aim_tier"] == "user"
    assert str(entry["user_aim_at"]).endswith("Z")


def test_the_hand_set_aim_tiers_on_sessions_j(store: Store) -> None:
    for sid in ("l1", "t1", "r1", "p1"):
        store.ensure(sid, cwd="/r/voice")
    store.set_aim("l1", "typed", set_by="user")
    store.set_aim("l1", "launched goal", set_by="launch")
    store.set_aim("t1", "typed goal", set_by="user")
    store.set_aim("t1", "the tool's rewrite", set_by="tool")
    store.set_aim("r1", "copied over", set_by="relay")
    store.update_fields("p1", aim="pre-history goal")
    lives = [_live(sid, 11 + i) for i, sid in enumerate(("l1", "t1", "r1", "p1"))]
    out = {e["session_id"]: e for e in _collect(store, lives, {}, None)}
    got = {
        sid: (e["user_aim"], e["user_aim_by"], e["user_aim_tier"], e["user_aim_at"] is None)
        for sid, e in out.items()
    }
    assert got == {
        "l1": ("launched goal", "launch", "user", False),
        "t1": ("typed goal", "user", "user", False),
        "r1": ("copied over", "relay", "unstamped", False),
        "p1": ("pre-history goal", None, "unstamped", True),
    }


def test_a_session_with_only_tool_rows_has_no_user_aim(store: Store) -> None:
    store.ensure("t2", cwd="/r/voice")
    store.set_aim("t2", "the tool's", set_by="tool")
    entry = _only(_collect(store, [_live("t2", 11)], {}, None))
    assert entry["user_aim"] is None and entry["user_aim_tier"] is None
    assert entry["display_name"] == "the tool's"  # the old field is untouched
