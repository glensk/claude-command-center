"""Terminal-agnostic focus, peek and park resolution with the registry identity check.

``termfocus`` proves a tty still belongs to the claude process the terminal registry
recorded (pid + ``ps`` start stamp + tty) before ccc focuses, peeks or parks on it; a reused
tty refuses. Every OS boundary (``ps``, the start stamp, AppleScript) is a table here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from command_center import peek, termfocus, terminal
from command_center.adapters import ClaudeAdapter
from command_center.snapshot import PsRow
from command_center.store import Store

START = "Fri Dec 18 10:00:00 2026"


def _table(**ttys: str) -> dict[int, Any]:
    """A ``ps`` table: ``p<pid>="ttysNNN"`` → a claude process on that tty."""
    return {int(k[1:]): PsRow(1, tty, "S", "claude") for k, tty in ttys.items()}


@pytest.fixture(name="starts")
def _starts(monkeypatch: pytest.MonkeyPatch) -> dict[int, str]:
    """The live start stamp per pid (``terminal.pid_start``), editable by the test."""
    stamps: dict[int, str] = {}
    monkeypatch.setattr(terminal, "pid_start", lambda pid: stamps.get(pid, ""))
    return stamps


def _row(store: Store, sid: str, **fields: Any) -> None:
    store.ensure(sid, cwd="/Users/x/repo")
    store.update_fields(sid, **fields)


_RECORDED = {
    "last_seen_pid": 41,
    "term_pid": 41,
    "term_pid_start": START,
    "term_tty": "/dev/ttys041",
    "term_backend": "ghostty",
}


@pytest.mark.parametrize(
    ("fields", "table", "start", "live_pid", "kind"),
    [
        ({}, {"p41": "ttys041"}, START, 0, termfocus.INCARNATION_NONE),
        (_RECORDED, {"p41": "ttys041"}, START, 0, termfocus.INCARNATION_OK),
        (_RECORDED, {"p41": "ttys041"}, START, 41, termfocus.INCARNATION_OK),
        (_RECORDED, {"p41": "ttys041"}, START, 52, termfocus.INCARNATION_MISMATCH),
        (_RECORDED, {"p52": "ttys041"}, START, 0, termfocus.INCARNATION_MISMATCH),
        (_RECORDED, {"p41": "ttys041"}, "Sat Dec 19 09:00:00 2026", 0, "mismatch"),
        (_RECORDED, {"p41": "ttys050"}, START, 0, termfocus.INCARNATION_MISMATCH),
        (_RECORDED, {}, START, 0, termfocus.INCARNATION_UNREADABLE),
        (_RECORDED, {"p41": "ttys041"}, "", 0, termfocus.INCARNATION_UNREADABLE),
    ],
    ids=[
        "nothing-recorded",
        "same-incarnation",
        "same-live-pid",
        "session-runs-as-another-pid",
        "pid-gone",
        "pid-recycled",
        "tty-moved",
        "ps-unreadable",
        "start-unreadable",
    ],
)
def test_check_incarnation(  # noqa: PLR0913  pylint: disable=too-many-arguments,too-many-positional-arguments
    tmp_path: Path,
    starts: dict[int, str],
    fields: dict[str, Any],
    table: dict[str, str],
    start: str,
    live_pid: int,
    kind: str,
) -> None:
    """Only the recorded pid, with the recorded start stamp, on the recorded tty passes."""
    starts.update({41: start, 52: START})
    with Store(tmp_path / "state.db") as store:
        _row(store, "s", **fields)
        session = store.get("s")
    assert session is not None
    check = termfocus.check_incarnation(session, _table(**table), live_pid)
    assert check.kind == kind
    assert check.ok == (kind == termfocus.INCARNATION_OK)
    assert (check.tty == "/dev/ttys041") == check.ok
    assert bool(check.reason) != check.ok


def test_focus_tracked_refuses_a_reused_tty_and_focuses_a_verified_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starts: dict[int, str]
) -> None:
    """A tty now held by another claude incarnation is never focused (no rung runs); the
    verified tty is focused in the RECORDED terminal; a moved row's iTerm UUID is unused."""
    table = _table(p41="ttys041")
    monkeypatch.setattr(terminal, "ps_table", lambda: table)
    calls: list[tuple[str, ...]] = []

    def _focus(tty: str, app: str) -> str:
        calls.append(("tty", tty, app))
        return app

    def _other(rung: str) -> Any:
        def _call(sid: str) -> bool:
            calls.append((rung, sid))
            return True

        return _call

    monkeypatch.setattr(terminal, "focus_session", _focus)
    monkeypatch.setattr(terminal, "focus_iterm_session", _other("uuid"))
    monkeypatch.setattr(terminal, "focus_tmux_window", _other("tmux"))
    with Store(tmp_path / "state.db") as store:
        _row(store, "s", iterm_session_id="w0t0p0:OLD", **_RECORDED)
        session = store.get("s")
    assert session is not None
    starts[41] = "Sat Dec 19 09:00:00 2026"  # pid 41 was recycled into a new claude
    refused = termfocus.focus_tracked(session, 41)
    assert refused.where == "" and "different process" in refused.reason
    assert not calls
    starts[41] = START
    assert termfocus.focus_tracked(session, 41).where == "ghostty"
    assert calls == [("tty", "/dev/ttys041", "ghostty")]


def test_resolve_focused_by_tty_and_uuid(tmp_path: Path, starts: dict[int, str]) -> None:
    """The focused tty → its claude → its row, verified; a legacy iTerm row (no identity
    recorded) still resolves by UUID, but never by a bare tty."""
    starts[41] = START
    table = _table(p41="ttys041", p60="ttys060")
    with Store(tmp_path / "state.db") as store:
        _row(store, "ghost", **_RECORDED)
        _row(store, "legacy", iterm_session_id="w0t0p0:UUID-L", last_seen_pid=60)
        found = termfocus.resolve_focused(store, tty="/dev/ttys041", table=table)
        assert found.session is not None and found.session.session_id == "ghost"
        assert termfocus.resolve_focused(store, uuid="UUID-L", table=table).session is not None
        bare = termfocus.resolve_focused(store, tty="/dev/ttys060", table=table)
        assert bare.session is None and "no terminal identity" in bare.refused
        assert termfocus.resolve_focused(store, tty="/dev/ttys099", table=table).refused == ""


@dataclass
class TableFrontmost:
    """A :class:`peek.Frontmost` answered from the test's table."""

    uuid_value: str | None = None
    tty_value: str | None = None
    cwd_value: str | None = None

    def uuid(self) -> str | None:
        return self.uuid_value

    def cwd(self) -> str | None:
        return self.cwd_value

    def tty(self) -> str | None:
        return self.tty_value

    def is_ccc_tui(self) -> bool:
        return False


def _transcript(home: Path, sid: str, prompt: str) -> None:
    project = home / "projects" / "-Users-x-repo"
    project.mkdir(parents=True, exist_ok=True)
    record = {"type": "user", "message": {"role": "user", "content": prompt}}
    (project / f"{sid}.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")


def test_peek_on_a_ghostty_tab_shows_its_session_or_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starts: dict[int, str]
) -> None:
    """s+p over a Ghostty tab: the tab's verified session is shown; once the tty belongs
    to another claude incarnation the panel refuses — no cwd guess in its place."""
    table = _table(p41="ttys041")
    monkeypatch.setattr(terminal, "ps_table", lambda: table)
    monkeypatch.setattr("command_center.jump.find_ccc_tty", lambda: None)
    adapter = ClaudeAdapter(claude_home=tmp_path)
    _transcript(tmp_path, "ghost", "the ghostty prompt")
    front = TableFrontmost(tty_value="/dev/ttys041", cwd_value="/Users/x/repo")
    with Store(tmp_path / "state.db") as store:
        _row(store, "ghost", **_RECORDED)
        starts[41] = START
        data = peek.resolve_peek(adapter=adapter, store=store, frontmost=front)
        assert data.resolved and data.session_id == "ghost"
        assert data.prompts == ["the ghostty prompt"]
        starts[41] = "Sat Dec 19 09:00:00 2026"
        refused = peek.resolve_peek(adapter=adapter, store=store, frontmost=front)
        assert not refused.resolved and "not shown" in refused.label


def test_default_frontmost_asks_only_the_terminal_in_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ghostty in front: iTerm's current session is never asked; iTerm in front: it is."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.setattr(peek, "frontmost_iterm_uuid", lambda: "UUID-I")
    monkeypatch.setattr(peek, "frontmost_app", lambda: "ghostty")
    assert peek.default_frontmost().uuid() is None
    monkeypatch.setattr(peek, "frontmost_app", lambda: "iterm")
    assert peek.default_frontmost().uuid() == "UUID-I"
