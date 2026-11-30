"""Tests for the opt-in auto-close of throwaway PARKED sessions (tp#2978)."""

# pylint: disable=unused-argument  # the stub adapter mirrors the Adapter signatures

from __future__ import annotations

from pathlib import Path

import pytest

from command_center import autoclose, config, core
from command_center.core import reconcile
from command_center.models import LiveSession, Session, Status
from command_center.store import Store

DEFAULT_PATTERNS = autoclose.parse_patterns(config.AUTO_CLOSE_PARKED_PATTERNS)


class _Adapter:
    """No live sessions unless *live* names one (``sid``, ``cwd``)."""

    name = "claude"

    def __init__(self, live: tuple[str, str] | None = None) -> None:
        self._live = live

    def discover(self) -> list[LiveSession]:
        if self._live is None:
            return []
        sid, cwd = self._live
        return [LiveSession(pid=4242, session_id=sid, cwd=cwd, alive=True)]

    def last_activity_ms(self, live: LiveSession) -> int:
        return 0

    def is_oneshot_headless(self, cwd: str, session_id: str) -> bool:
        return False

    def is_halted(self, cwd: str, session_id: str) -> bool:
        return False

    def claude_version(self, cwd: str, session_id: str) -> str | None:
        return None

    def probe(self) -> bool:
        return True

    def has_background_task(self, pid: int) -> bool:
        return False

    def uses_codex_workflow(self, cwd: str, session_id: str) -> bool:
        return False


def _enable(monkeypatch: pytest.MonkeyPatch, on: bool = True) -> None:
    cfg = config.Config(auto_close_parked=on)
    monkeypatch.setattr(autoclose.config, "load_config", lambda: cfg)


@pytest.mark.parametrize(
    ("fields", "hit"),
    [
        ({"name": "Canary tp2372 F4b staff_accept", "cwd": "/repo/x"}, "name:*canary*"),
        ({"aim": "B6 CANARY: enroll key", "cwd": "/repo/x"}, "name:*canary*"),
        ({"short_aim": "run the canary", "cwd": "/repo/x"}, "name:*canary*"),
        ({"name": "work", "cwd": "/private/tmp/tp2372-f4b/canary"}, "cwd:*/tmp/*"),
        ({"name": "work", "cwd": "/tmp"}, "cwd:*/tmp/*"),
        ({"name": "work", "cwd": "/tmp/x"}, "cwd:*/tmp/*"),
        ({"name": "work", "cwd": "/home/u/tmp/scratch"}, "cwd:*/tmp/*"),
        ({"name": "w-tp1-ab", "cwd": "/repo/r/.worktrees.noindex/tp1"}, "cwd:*.noindex*"),
        ({"name": "x .noindex y", "cwd": "/repo/x"}, "name:*.noindex*"),
        ({"name": "work", "cwd": "/repo/tmpfiles"}, ""),
        ({"name": "work", "cwd": "/repo/mytmp/x"}, ""),
        ({"name": "work", "cwd": "/repo/canary-app"}, ""),  # canary is a name pattern only
        ({"name": None, "aim": None, "cwd": ""}, ""),
    ],
)
def test_default_patterns_match(fields: dict[str, str | None], hit: str) -> None:
    session = Session(session_id="s", **fields)  # type: ignore[arg-type]
    assert autoclose.matching_pattern(session, DEFAULT_PATTERNS) == hit


def test_parse_patterns_drops_malformed_entries() -> None:
    got = autoclose.parse_patterns(["name:*A*", "bogus:*x*", "noprefix", "cwd:", 7, " CWD : /T/* "])
    assert got == [("name", "*a*"), ("cwd", "/t/*")]


def test_active_patterns_is_empty_while_the_feature_is_off() -> None:
    assert not config.Config().auto_close_parked  # inert default
    assert not autoclose.active_patterns(config.Config())
    assert autoclose.active_patterns(config.Config(auto_close_parked=True)) == DEFAULT_PATTERNS


def test_eligible_skips_draft_done_and_archived() -> None:
    assert autoclose.eligible(Session(session_id="a"))
    assert not autoclose.eligible(Session(session_id="a", draft=True))
    assert not autoclose.eligible(Session(session_id="a", done=True))
    assert not autoclose.eligible(Session(session_id="a", archived=True))
    assert autoclose.eligible(Session(session_id="a", handed_off_to="b"))  # chain decides


def _seed(store: Store, sid: str, cwd: str, *, name: str = "work", **extra: object) -> None:
    store.ensure(sid)
    store.update_fields(sid, cwd=cwd, name=name, status=Status.IDLE.value, **extra)


def test_reconcile_closes_a_matching_parked_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gone canary row is parked, then done + archived in the same pass, sub-goals ticked."""
    _enable(monkeypatch)
    monkeypatch.setenv("CCC_HOME", str(tmp_path / "home"))
    store = Store(tmp_path / "s.db")
    _seed(store, "canary", "/private/tmp/tp2372-f4b/canary", name="Canary F4b")
    store.set_subgoals("canary", ["step one", "step two"])
    _seed(store, "keep", "/repo/real")

    rows = {r.session.session_id for r in core.build_rows(store, _Adapter(), include_done=True)}

    got = store.get("canary")
    assert got is not None
    assert got.done and got.archived and got.status == Status.DONE.value and got.done_at > 0
    assert all(sg.checked for sg in store.list_subgoals("canary"))
    assert "canary" not in rows  # gone from the dashboard in the pass that closed it
    kept = store.get("keep")
    assert kept is not None and not kept.done and not kept.archived
    assert kept.status == Status.PARKED.value
    log = (tmp_path / "home" / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "canary\tauto-close-parked\t" in log and "matched name:*canary*" in log
    store.close()


def test_reconcile_never_closes_a_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    store = Store(tmp_path / "s.db")
    _seed(store, "live", "/tmp/canary")
    reconcile(store, _Adapter(live=("live", "/tmp/canary")))
    got = store.get("live")
    assert got is not None and not got.done and not got.archived
    store.close()


def test_reconcile_leaves_drafts_and_unknown_successor_handoffs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    store = Store(tmp_path / "s.db")
    _seed(store, "draft", "/tmp/job", draft=True)
    _seed(store, "handed", "/tmp/job", handed_off_to="succ")
    reconcile(store, _Adapter())
    for sid in ("draft", "handed"):
        got = store.get(sid)
        assert got is not None and not got.done and not got.archived, sid
    store.close()


def test_reconcile_closes_nothing_while_the_feature_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, on=False)
    store = Store(tmp_path / "s.db")
    _seed(store, "canary", "/tmp/canary", name="canary")
    reconcile(store, _Adapter())
    got = store.get("canary")
    assert got is not None and got.status == Status.PARKED.value
    assert not got.done and not got.archived
    store.close()


def test_reconcile_closes_a_handed_off_row_whose_chain_ends_matching_and_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``src ⇢ mid ⇢ end``, all canary, none live: every row of the chain is closed."""
    _enable(monkeypatch)
    store = Store(tmp_path / "s.db")
    _seed(store, "src", "/tmp/canary", handed_off_to="mid")
    _seed(store, "mid", "/tmp/canary", handed_off_to="end")
    _seed(store, "end", "/tmp/canary")
    reconcile(store, _Adapter())
    for sid in ("src", "mid", "end"):
        got = store.get(sid)
        assert got is not None and got.done and got.archived, sid
    store.close()


@pytest.mark.parametrize(
    ("end_cwd", "end_draft", "live_end"),
    [
        ("/tmp/canary", False, True),  # the chain leads to a live session
        ("/repo/real", False, False),  # the end does not match
        ("/tmp/canary", True, False),  # the successor never launched
    ],
)
def test_reconcile_keeps_a_handed_off_row_whose_chain_is_not_closable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    end_cwd: str,
    end_draft: bool,
    live_end: bool,
) -> None:
    _enable(monkeypatch)
    store = Store(tmp_path / "s.db")
    _seed(store, "src", "/tmp/canary", handed_off_to="end")
    _seed(store, "end", end_cwd, draft=end_draft)
    reconcile(store, _Adapter(live=("end", end_cwd) if live_end else None))
    got = store.get("src")
    assert got is not None and not got.done and not got.archived
    assert got.status == Status.HANDED_OFF.value
    store.close()


def test_chain_closable_fails_closed_on_missing_successor_and_cycle(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    _seed(store, "a", "/tmp/x", handed_off_to="ghost")
    _seed(store, "b", "/tmp/x", handed_off_to="c")
    _seed(store, "c", "/tmp/x", handed_off_to="b")
    for sid in ("a", "b"):
        row = store.get(sid)
        assert row is not None
        assert not autoclose.chain_closable(store, row, DEFAULT_PATTERNS, set()), sid
    assert autoclose.chain_closable(store, Session(session_id="z"), DEFAULT_PATTERNS, set())
    store.close()
