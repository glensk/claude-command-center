"""Tests for core.build_rows (done-age filtering)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

import pytest
from corestub import _BASE, _codex_usage, _LiveAdapter, _StubAdapter

from command_center import usage
from command_center.core import build_rows
from command_center.models import (
    LiveSession,
    Status,
    TranscriptScan,
    now_ms,
)
from command_center.store import Store

_DAY = 86_400_000


@pytest.fixture(autouse=True)
def _repo_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point category grouping at the generic ``_BASE`` tree via ``$GIT_BASE``."""
    monkeypatch.setenv("GIT_BASE", _BASE)


class _BgAdapter(_StubAdapter):
    """Reports one idle live session that has a running background task."""

    def __init__(self, session_id: str, cwd: str) -> None:
        self._live = LiveSession(
            pid=4321, session_id=session_id, cwd=cwd, raw_status="idle", alive=True
        )

    def discover(self) -> list[LiveSession]:
        return [self._live]

    def has_background_task(self, pid: int) -> bool:
        return True


def test_reconcile_marks_snoozed_when_background_task_live(tmp_path: Path) -> None:
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")
    store.ensure("bg")
    store.update_fields("bg", cwd="/x", status=Status.IDLE.value)
    reconcile(store, _BgAdapter("bg", "/x"))
    session = store.get("bg")
    assert session is not None
    assert session.status == Status.SNOOZED.value  # idle + live bg task → 💤
    store.close()


@pytest.mark.parametrize(
    ("tail", "want"),
    [
        ('{"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}', "snz"),
        ('{"type": "user", "message": {"content": "go on"}}', "wrk"),
        (None, "wrk"),
    ],
)
def test_reconcile_shell_status_reads_the_transcript_turn(
    tmp_path: Path, tail: str | None, want: str
) -> None:
    """tp#1662: ``shell`` with an ended turn + a live bg task is SNOOZED, else WORKING."""
    from command_center.core import reconcile

    transcript = tmp_path / "t.jsonl"
    if tail is not None:
        transcript.write_text(tail + "\n", encoding="utf-8")

    class _ShellAdapter(_LiveAdapter):
        def transcript_path(self, *_args: object) -> Path | None:
            return transcript if tail is not None else None

    store = Store(tmp_path / "s.db")
    store.ensure("sh")
    store.update_fields("sh", cwd="/x", status=Status.IDLE.value)
    reconcile(store, _ShellAdapter("sh", "/x", raw_status="shell", background=True))
    session = store.get("sh")
    assert session is not None
    expected = Status.SNOOZED if want == "snz" else Status.WORKING
    assert session.status == expected.value
    store.close()


def test_build_rows_exposes_codex_workflow_from_job_type_and_adapter(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    store.ensure("draft-launched", cwd="/repo")
    store.update_fields("draft-launched", job_type="codex")
    store.ensure("manual", cwd="/repo")
    store.ensure("plain", cwd="/repo")

    class _WorkflowAdapter(_StubAdapter):
        def uses_codex_workflow(self, cwd: str, session_id: str) -> bool:
            return session_id == "manual"

    rows = {r.session.session_id: r for r in build_rows(store, _WorkflowAdapter())}
    assert rows["draft-launched"].uses_codex_workflow is True
    assert rows["manual"].uses_codex_workflow is True
    assert rows["plain"].uses_codex_workflow is False
    store.close()


def test_reconcile_marks_waiting_codex_when_idle_workflow_and_usage_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.core import reconcile

    monkeypatch.setattr(usage, "read_codex_usage", lambda: _codex_usage(100.0))
    store = Store(tmp_path / "s.db")
    store.ensure("codex", cwd="/repo")
    reconcile(store, _LiveAdapter("codex", uses_codex=True))
    session = store.get("codex")
    assert session is not None
    assert session.status == Status.WAITING_CODEX.value
    store.close()


def test_reconcile_waiting_codex_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center.core import reconcile

    def status_for(
        sid: str,
        *,
        pct: float = 100.0,
        uses_codex: bool = True,
        raw_status: str = "idle",
        halted: bool = False,
        background: bool = False,
    ) -> Status:
        monkeypatch.setattr(usage, "read_codex_usage", lambda: _codex_usage(pct))
        store = Store(tmp_path / f"{sid}.db")
        store.ensure(sid, cwd="/repo")
        reconcile(
            store,
            _LiveAdapter(
                sid,
                uses_codex=uses_codex,
                raw_status=raw_status,
                halted=halted,
                background=background,
            ),
        )
        got = store.get(sid)
        store.close()
        assert got is not None
        return Status(got.status)

    assert status_for("healthy", pct=20.0) is Status.IDLE
    assert status_for("plain", uses_codex=False) is Status.IDLE
    assert status_for("working", raw_status="busy") is Status.WORKING
    assert status_for("waiting", raw_status="waiting") is Status.WAITING_INPUT
    assert status_for("halted", halted=True) is Status.HALTED
    assert status_for("bg", background=True) is Status.SNOOZED


def test_done_age_filter(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    store.ensure("recent")
    store.update_fields("recent", done=True, status=Status.DONE.value, done_at=now_ms() - _DAY)
    store.ensure("old")
    store.update_fields("old", done=True, status=Status.DONE.value, done_at=now_ms() - 10 * _DAY)
    store.ensure("active")
    store.update_fields("active", status=Status.IDLE.value)

    adapter = _StubAdapter()
    all_ids = {r.session.session_id for r in build_rows(store, adapter, done_max_age_days=0)}
    assert {"recent", "old", "active"} <= all_ids  # 0 = show every done session

    recent_ids = {r.session.session_id for r in build_rows(store, adapter, done_max_age_days=3)}
    assert "recent" in recent_ids
    assert "active" in recent_ids
    assert "old" not in recent_ids  # finished > 3 days ago is hidden
    store.close()


def test_done_open_session_stays_active_only_closed_is_finished(tmp_path: Path) -> None:
    """A done session that is still open stays in the active list (not FINISHED) and is
    never hidden by the finished filter; only a done session whose process is gone is
    treated as finished."""
    repo = f"{_BASE}/sdsc"
    store = Store(tmp_path / "s.db")
    store.ensure("done-open", cwd=f"{repo}/repo-x")
    store.update_fields("done-open", done=True, status=Status.DONE.value, done_at=now_ms())
    store.ensure("done-closed", cwd=f"{repo}/repo-y")
    store.update_fields("done-closed", done=True, status=Status.DONE.value, done_at=now_ms())

    class _OneLiveAdapter(_StubAdapter):
        def discover(self) -> list[LiveSession]:
            # done-open is still registered & alive; done-closed is not.
            return [LiveSession(pid=1, session_id="done-open", cwd=f"{repo}/repo-x", alive=True)]

    adapter = _OneLiveAdapter()
    # Finished hidden (TUI default): the open done session survives, the closed one is gone.
    hidden = {r.session.session_id: r for r in build_rows(store, adapter, include_done=False)}
    assert "done-open" in hidden
    assert hidden["done-open"].is_open is True
    assert hidden["done-open"].is_finished is False  # stays in place, shown with a ✓
    assert "done-closed" not in hidden  # only the closed one is filtered out

    # Finished shown: the closed one returns and is the only one classified finished.
    shown = {r.session.session_id: r for r in build_rows(store, adapter, include_done=True)}
    assert shown["done-closed"].is_finished is True
    assert shown["done-open"].is_finished is False
    store.close()


def test_reconcile_heals_done_session_stamped_parked(tmp_path: Path) -> None:
    """A done session that a later close stamped PARKED is healed back to DONE by
    reconcile, so it classifies as finished (sinks to the FINISHED section) instead
    of lingering in the active list as a parked row."""
    store = Store(tmp_path / "s.db")
    store.ensure("done-parked")
    store.update_fields("done-parked", done=True, status=Status.PARKED.value, done_at=now_ms())

    rows = {r.session.session_id: r for r in build_rows(store, _StubAdapter())}
    got = store.get("done-parked")
    assert got is not None and got.status == Status.DONE.value  # healed by reconcile
    assert rows["done-parked"].status is Status.DONE
    assert rows["done-parked"].is_finished is True  # FINISHED bucket, not active
    store.close()


def test_reconcile_stamps_closed_at_on_park_and_clears_on_reopen(tmp_path: Path) -> None:
    """closed_at records WHEN the process went away: stamped once on the live→gone
    transition, left untouched while the row stays parked, and cleared back to 0
    the moment the session is observed live again (resume/reopen)."""
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")
    store.ensure("s1")
    store.update_fields("s1", cwd="/x", status=Status.IDLE.value)
    before = now_ms()
    reconcile(store, _StubAdapter())  # process gone: idle → parked, stamp the close
    session = store.get("s1")
    assert session is not None
    assert session.status == Status.PARKED.value
    assert session.closed_at >= before
    stamp = session.closed_at
    reconcile(store, _StubAdapter())  # already parked: the stamp is not re-written
    session = store.get("s1")
    assert session is not None and session.closed_at == stamp
    reconcile(store, _LiveAdapter("s1", "/x"))  # reopened: the stamp is cleared
    session = store.get("s1")
    assert session is not None and session.closed_at == 0
    store.close()


def _handed_off(store: Store, source: str, target: str, states: tuple[str, ...]) -> None:
    """A source with lineage to *target* and its transfer walked through *states*."""
    from command_center.transfer_store import Transfer

    store.ensure(source)
    store.update_fields(source, cwd="/x", status=Status.IDLE.value, closed_at=0)
    store.ensure(target)
    transfer = store.create_transfer(
        Transfer(transfer_id="t" + source, source_session=source, target_session=target), 1
    )
    for state in states:
        assert store.transition_transfer(transfer.transfer_id, state, 2)
    store.set_handoff_lineage(source, target, 3)


@pytest.mark.parametrize("states", [("opened", "accepted"), ("opened", "accepted", "finalized")])
def test_reconcile_closes_a_gone_source_once_its_handoff_is_done(
    tmp_path: Path, states: tuple[str, ...]
) -> None:
    """Accepted/finalized + process gone → done (FINISHED), lineage kept for the ⇢ marker."""
    from command_center.core import reconcile
    from command_center.models import handoff_marker

    store = Store(tmp_path / "s.db")
    _handed_off(store, "src", "successor-id", states)
    before = now_ms()
    reconcile(store, _StubAdapter())
    got = store.get("src")
    assert got is not None and got.done is True
    assert got.status == Status.DONE.value and got.done_at >= before
    assert got.handed_off_to == "successor-id" and got.handed_off_at == 3
    assert got.closed_at >= before
    assert handoff_marker(got) == "⇢ successo"
    successor = store.get("successor-id")
    assert successor is not None and successor.handed_off_from == "src"
    rows = {r.session.session_id: r for r in build_rows(store, _StubAdapter())}
    assert rows["src"].status is Status.DONE and rows["src"].is_finished is True
    # An idempotent finalize re-run rewrites the lineage but never lifts it out of FINISHED.
    store.set_handoff_lineage("src", "successor-id", 4)
    again = store.get("src")
    assert again is not None and again.status == Status.DONE.value and again.done is True
    store.close()


def test_reconcile_keeps_a_live_accepted_source_open(tmp_path: Path) -> None:
    """The successor accepted but the source's process is still alive → not closed."""
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")
    _handed_off(store, "src", "successor-id", ("opened", "accepted"))
    reconcile(store, _LiveAdapter("src", "/x"))
    got = store.get("src")
    assert got is not None and got.done is False
    assert got.status == Status.HANDED_OFF.value
    store.close()


def test_reconcile_closes_a_source_whose_registry_entry_is_dead(tmp_path: Path) -> None:
    """A stale registry entry (pid gone) of a finished handoff counts as process gone."""
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")
    _handed_off(store, "src", "successor-id", ("opened", "accepted"))
    adapter = _LiveAdapter("src", "/x")
    adapter._live.alive = False
    reconcile(store, adapter)
    got = store.get("src")
    assert got is not None and got.done is True and got.status == Status.DONE.value
    assert got.handed_off_to == "successor-id"
    store.close()


@pytest.mark.parametrize("states", [(), ("opened",), ("failed",), ("opened", "failed")])
def test_reconcile_keeps_a_source_whose_transfer_is_not_accepted(
    tmp_path: Path, states: tuple[str, ...]
) -> None:
    """prepared / opened / failed → stays HANDED_OFF (not done), even with its process gone."""
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")
    _handed_off(store, "src", "successor-id", states)
    reconcile(store, _StubAdapter())
    got = store.get("src")
    assert got is not None and got.done is False
    assert got.status == Status.HANDED_OFF.value and got.handed_off_to == "successor-id"
    store.close()


def test_reconcile_stamps_claude_version(tmp_path: Path) -> None:
    """reconcile() records the live session's Claude Code version, but a read miss
    (None) never clobbers a previously-stored value."""
    from command_center.core import reconcile

    store = Store(tmp_path / "s.db")

    class _VersionAdapter(_StubAdapter):
        def __init__(self, version: str | None) -> None:
            self._version = version

        def discover(self) -> list[LiveSession]:
            return [LiveSession(pid=1, session_id="s1", cwd="/repo", alive=True)]

        def claude_version(self, cwd: str, session_id: str) -> str | None:
            return self._version

    reconcile(store, _VersionAdapter("2.1.193"))
    assert store.get("s1").version == "2.1.193"  # type: ignore[union-attr]

    # A later pass that fails to read the version must keep the stored one.
    reconcile(store, _VersionAdapter(None))
    assert store.get("s1").version == "2.1.193"  # type: ignore[union-attr]
    store.close()


class _ModelEffortAdapter(_StubAdapter):
    """One live idle session that reports an OBSERVED model + an optional --effort flag."""

    def __init__(
        self, sid: str, cwd: str = "/repo", *, model: str | None = None, effort: str | None = None
    ) -> None:
        self._live = LiveSession(pid=4321, session_id=sid, cwd=cwd, raw_status="idle", alive=True)
        self._model = model
        self._effort = effort

    def discover(self) -> list[LiveSession]:
        return [self._live]

    def observed_model(self, cwd: str, session_id: str) -> str | None:
        return self._model

    def session_effort(self, pid: int) -> str | None:
        return self._effort


def test_reconcile_persists_observed_model_and_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.core import reconcile

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))

    # (a) an explicit --effort flag is authoritative; the model is reverse-mapped to its
    # ccc choice label.
    store = Store(tmp_path / "a.db")
    store.ensure("a", cwd="/repo")
    reconcile(store, _ModelEffortAdapter("a", model="claude-fable-5", effort="xhigh"))
    got = store.get("a")
    assert got is not None and got.model == "fable-5" and got.effort == "xhigh"
    store.close()

    # (b) no flag + a settings.json effortLevel → fill the empty effort ONCE from that default.
    (home / "settings.json").write_text('{"effortLevel": "high"}', encoding="utf-8")
    store = Store(tmp_path / "b.db")
    store.ensure("b", cwd="/repo")
    reconcile(store, _ModelEffortAdapter("b", model="claude-opus-4-8", effort=None))
    got = store.get("b")
    assert got is not None and got.model == "opus-4.8" and got.effort == "high"
    store.close()

    # (c) no flag but effort already set → the settings default must NOT backfill a stored value.
    store = Store(tmp_path / "c.db")
    store.ensure("c", cwd="/repo")
    store.update_fields("c", effort="low")
    reconcile(store, _ModelEffortAdapter("c", model="claude-fable-5", effort=None))
    got = store.get("c")
    assert got is not None and got.effort == "low"  # preserved, never overwritten
    store.close()


def test_reconcile_persists_observed_model_for_parked_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parked (non-live) session's model still updates from its transcript; effort is not
    touched, and an unchanged pass writes nothing (byte-stable)."""
    from command_center.core import reconcile

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()

    class _ParkedModelAdapter(_StubAdapter):
        # No live sessions (discover → []); reports an observed model for the parked row.
        def observed_model(self, cwd: str, session_id: str) -> str | None:
            return "claude-fable-5"

    store = Store(tmp_path / "s.db")
    store.ensure("p", cwd="/repo")
    store.update_fields("p", status=Status.PARKED.value)
    reconcile(store, _ParkedModelAdapter())
    got = store.get("p")
    assert got is not None and got.model == "fable-5"  # captured from the transcript
    assert got.effort == ""  # never captured for a non-live session

    # A second, unchanged pass must not write (model already stored, status already parked).
    calls: list[str] = []
    orig = store.update_fields

    def _spy(session_id: str, **fields: object) -> None:
        calls.append(session_id)
        orig(session_id, **fields)

    monkeypatch.setattr(store, "update_fields", _spy)
    reconcile(store, _ParkedModelAdapter())
    assert calls == []  # byte-stable: nothing changed → no store write
    store.close()


class _ScanAdapter(_StubAdapter):
    """Stub with the ``scan_transcript`` capability, recording what it was handed.

    Mimics the real contract: given a *prior* row (the file is unchanged) it returns that
    SAME object, so the caller can tell "nothing to persist" by identity.
    """

    def __init__(
        self, live: str | None = None, *, model: str = "claude-fable-5", codex: bool = False
    ) -> None:
        self._live = (
            LiveSession(pid=4321, session_id=live, cwd="/repo", raw_status="idle", alive=True)
            if live
            else None
        )
        self._model = model
        self._codex = codex
        self.calls: list[str] = []
        self.priors: list[TranscriptScan | None] = []

    def discover(self) -> list[LiveSession]:
        return [self._live] if self._live is not None else []

    def scan_transcript(
        self, cwd: str, session_id: str, prior: TranscriptScan | None
    ) -> TranscriptScan | None:
        self.calls.append(session_id)
        self.priors.append(prior)
        if prior is not None:
            return prior  # unchanged transcript → the caller's own object back
        return TranscriptScan(
            session_id=session_id,
            path=f"/transcripts/{session_id}.jsonl",
            mtime_ns=1_700_000_000_000_000_000,
            size=4096,
            model=self._model,
            codex=self._codex,
            codex_scanned_to=4096,
            scanned_at=1_700_000_000_000,
        )


def test_reconcile_persists_transcript_scans_and_reuses_them_next_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan rows are the cross-PROCESS cache: pass one scans every non-draft session
    and persists what it read; the next process hands those rows straight back to the
    adapter, which recognises the file as untouched and returns them unchanged — so
    nothing is re-read and nothing is re-written."""
    from command_center.core import reconcile

    db = tmp_path / "s.db"
    store = Store(db)
    store.ensure("parked", cwd="/repo")
    store.create_draft("job", "/repo", "Ship the thing")  # a draft has no transcript
    adapter = _ScanAdapter(live="live1", codex=True)

    scans = reconcile(store, adapter)
    assert adapter.calls == ["live1", "parked"]  # the draft is never scanned
    assert adapter.priors == [None, None]  # nothing persisted yet
    assert set(scans) == {"live1", "parked"}
    stored = store.transcript_scans()
    assert set(stored) == {"live1", "parked"}
    assert stored["parked"] == scans["parked"]
    for sid in ("live1", "parked"):
        session = store.get(sid)
        assert session is not None and session.model == "fable-5"  # model_label of the raw id
    store.close()

    # A FRESH process (new Store on the same file) starts from the persisted rows.
    store = Store(db)
    adapter = _ScanAdapter(live="live1")
    before = store.transcript_scans()
    batches: list[list[TranscriptScan]] = []
    orig = store.put_transcript_scans

    def _spy(scans_in: Iterable[TranscriptScan]) -> None:
        rows = list(scans_in)
        batches.append(rows)
        orig(rows)

    monkeypatch.setattr(store, "put_transcript_scans", _spy)
    reconcile(store, adapter)
    assert adapter.priors == [before["live1"], before["parked"]]
    assert batches == [[]]  # nothing dirty → the batch write is a no-op
    assert store.transcript_scans() == before  # byte-stable: same rows, same scanned_at
    store.close()


def test_build_rows_without_reconcile_uses_the_persisted_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``reconcile_first=False`` is the quick first paint: stored rows plus persisted
    transcript facts, with no reconcile, no transcript read and no usage read."""

    def _no_usage() -> usage.Usage | None:
        raise AssertionError("the quick paint must not read the Codex usage snapshot")

    monkeypatch.setattr(usage, "read_codex_usage", _no_usage)
    store = Store(tmp_path / "s.db")
    store.ensure("codexrow", cwd="/repo")
    store.ensure("plain", cwd="/repo")
    store.put_transcript_scans(
        [
            TranscriptScan("codexrow", "/t/codexrow.jsonl", 1, 2, "claude-fable-5", True, 2, 5),
            TranscriptScan("plain", "/t/plain.jsonl", 1, 2, "claude-fable-5", False, 2, 5),
        ]
    )
    adapter = _ScanAdapter()

    rows = {r.session.session_id: r for r in build_rows(store, adapter, reconcile_first=False)}
    assert adapter.calls == []  # no transcript touched at all
    assert rows["codexrow"].uses_codex_workflow is True  # read off the persisted scan
    assert rows["plain"].uses_codex_workflow is False
    session = store.get("plain")
    assert session is not None and session.status == Status.IDLE.value  # never reconciled
    store.close()


class _SeatAdapter(_StubAdapter):
    """One registry entry on *seat*; ``on_decided`` runs after reconcile has decided the
    row's seat and before it writes it (the version read sits between the two)."""

    def __init__(self, live: LiveSession, on_decided: Callable[[], None] | None = None) -> None:
        self._live = live
        self._on_decided = on_decided

    def discover(self) -> list[LiveSession]:
        return [self._live]

    def claude_version(self, cwd: str, session_id: str) -> str | None:
        if self._on_decided is not None:
            self._on_decided()
        return super().claude_version(cwd, session_id)


def _two_seats(tmp_path: Path) -> tuple[str, str]:
    source, target = tmp_path / "private", tmp_path / "work"
    source.mkdir()
    target.mkdir()
    return str(source), str(target)


def test_reconcile_seat_decision_before_the_picker_marker_writes_nothing(
    tmp_path: Path,
) -> None:
    """Reconcile decides on the parked process's target seat, a second connection commits
    the picker marker, then reconcile resumes: the row stays on the source."""
    from command_center.core import reconcile

    source, target = _two_seats(tmp_path)
    db = tmp_path / "s.db"
    with Store(db) as store, Store(db) as fencer:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", config_dir=source)
        fencer.admit_seat_move("s1", "a1")

        def marker() -> None:
            fencer.park_seat_on_picker("s1", "a1", source=source, target=target, failed_pid=77)

        live = LiveSession(pid=77, session_id="s1", cwd="/repo", alive=True, config_dir=target)
        reconcile(store, _SeatAdapter(live, marker))
        assert store.get("s1").config_dir == source  # type: ignore[union-attr]
        assert store.seat_fence("s1").state == "picker_parked"  # type: ignore[union-attr]


def test_reconcile_keeps_a_recovered_row_off_the_failed_incarnations_dead_entry(
    tmp_path: Path,
) -> None:
    """After the source recovery the failed target process's dead registry entry never
    re-stamps the row; a newer move clears the fence and the target stamps again."""
    from command_center.core import reconcile

    source, target = _two_seats(tmp_path)
    with Store(tmp_path / "s.db") as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", config_dir=target)
        store.admit_seat_move("s1", "a1")
        assert store.park_seat_on_picker(
            "s1", "a1", source=source, target=target, failed_pid=77, failed_pid_start="T0"
        )
        assert store.recover_seat_fence("s1", "a1", source)
        dead = LiveSession(pid=77, session_id="s1", cwd="/repo", alive=False, config_dir=target)
        reconcile(store, _SeatAdapter(dead))
        assert store.get("s1").config_dir == source  # type: ignore[union-attr]
        store.admit_seat_move("s1", "a2")
        live = LiveSession(pid=91, session_id="s1", cwd="/repo", alive=True, config_dir=target)
        reconcile(store, _SeatAdapter(live))
        assert store.get("s1").config_dir == target  # type: ignore[union-attr]
