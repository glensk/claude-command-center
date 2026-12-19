"""``ccc continue-session``: accept and status, hooks, retired markers and late await arms."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from continuestub import (
    SID,
    _arm_await,
    _as_successor,
    _group,
    _Harness,
    _hooks,
    _ok_hook,
    _opened_transfer,
    _script,
    _state,
)

from command_center import cli, continue_session
from command_center.models import (
    AIM_SET_BY_LAUNCH,
    AIM_SET_BY_TOOL,
    AIM_SET_BY_USER,
)
from command_center.store import Store


def test_accept_runs_hooks_with_placeholders_then_accepts(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "argv.log"
    hook = _script(
        tmp_path,
        "hook.sh",
        f'echo "$@" > {log}\necho \'{{"ok": true, "items": [], "next_steps": ["tp show 1"]}}\'\n',
    )
    _hooks(monkeypatch, [hook, "-S", "{old}", "--to", "{new}", "{label}", "{transfer}"])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert log.read_text(encoding="utf-8").split() == ["-S", SID, "--to", new, "private", tid]
    assert "next: tp show 1" in capsys.readouterr().out
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0  # duplicate: idempotent
    assert _state(tid) == "finalized"


def test_accept_carries_the_lineages_first_aim_as_the_anchor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1553: the successor's history starts with the source's FIRST AIM, its current
    AIM stays the handed-over one, and a second accept adds no duplicate row."""
    with Store() as store:
        store.set_aim(SID, "build B2: tp#1", set_by=AIM_SET_BY_USER)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with Store() as store:
        assert [r.aim for r in store.list_aim_history(new)] == ["build B2: tp#1"]
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        assert [r.aim for r in store.list_aim_history(new)] == ["tp#1 shipped", "build B2: tp#1"]
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == "build B2: tp#1" and successor.first_aim == "tp#1 shipped"


def test_accept_records_the_sources_thread_on_the_successor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1989: accept copies the thread id (the source's root) onto the successor; the
    draft carries none before accept, and a second accept changes nothing."""
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with Store() as store:
        draft = store.get(new)
        assert draft is not None and draft.thread_id is None
        store.update_fields(SID, thread_id="root-0")  # the source is itself a successor
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        successor = store.get(new)
        assert successor is not None and successor.thread_id == "root-0"
        assert store.thread_of(new) == "root-0"


def test_a_duplicate_accept_records_the_thread_a_crash_skipped(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.transfer_store import ACCEPTED

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
        draft = store.get(new)
        assert draft is not None and draft.thread_id is None
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        successor = store.get(new)
        assert successor is not None and successor.thread_id == SID


def test_a_duplicate_accept_carries_the_anchor_a_crash_skipped_and_never_reconciles(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1991: a crash right after the accepted CAS skipped ``carry_first_aim``; the
    duplicate accept re-runs it (once), but never ``_reconcile_successor_aim``: an AIM the
    successor changed since stays, and a source AIM changed since is not pulled in."""
    from command_center.transfer_store import ACCEPTED

    with Store() as store:
        store.set_aim(SID, "build B2: tp#1", set_by=AIM_SET_BY_USER)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
        assert [r.aim for r in store.list_aim_history(new)] == ["build B2: tp#1"]
        store.set_aim(new, "the successor's own goal", set_by=AIM_SET_BY_USER)
        store.set_aim(SID, "source changed later", set_by=AIM_SET_BY_USER)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history(new)] == [
            ("tp#1 shipped", "user"),
            ("build B2: tp#1", "user"),
            ("the successor's own goal", "user"),
        ]
        successor = store.get(new)
        assert successor is not None and successor.aim == "the successor's own goal"
        assert successor.first_aim == "tp#1 shipped"


def test_carry_first_aim_passes_the_root_down_the_chain() -> None:
    with Store() as store:
        for sid, aims in (("root", ["goal", "box 1"]), ("mid", ["box 2"]), ("leaf", ["box 3"])):
            store.ensure(sid, cwd="/repo")
            for aim in aims:
                store.set_aim(sid, aim)
        assert store.carry_first_aim("mid", "root")
        assert store.carry_first_aim("leaf", "mid")
        assert not store.carry_first_aim("leaf", "mid")  # idempotent
        assert not store.carry_first_aim("leaf", "nobody")  # no source history: no-op
        assert [r.aim for r in store.list_aim_history("leaf")] == ["goal", "box 3"]
        assert store.count_aim_history("leaf") == 2


def _source_aims(*revisions: tuple[str, str | None]) -> None:
    """Replace the source's AIM history with *revisions* (``(aim, set_by)``, oldest first)."""
    with Store() as store:
        store.conn.execute("DELETE FROM aim_history WHERE session_id = ?", (SID,))
        store.conn.commit()
        store.update_fields(SID, aim=None)
        for aim, set_by in revisions:
            store.set_aim(SID, aim, set_by=set_by)


def _accepted_successor(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Hand the source over and accept in the successor; return (transfer id, successor id)."""
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    return tid, new


def test_b6_successor_takes_the_latest_user_aim(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6 (a): user "A", tool "A: tp#1", user "B" → current AIM "B", `/aim (1)` "A"."""
    _source_aims(("A", AIM_SET_BY_USER), ("A: tp#1", AIM_SET_BY_TOOL), ("B", AIM_SET_BY_USER))
    _, new = _accepted_successor(harness, monkeypatch)
    with Store() as store:
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == "B" and successor.first_aim == "A"
        history = store.list_aim_history(new)
        assert [(r.aim, r.set_by) for r in history] == [("A", "user"), ("B", "user")]


@pytest.mark.parametrize(
    ("current", "expected"),
    [("B: tp#5, #6", "B"), ("tp#5", "A")],
    ids=["run-stripped-current", "run-only-current-falls-back-to-first"],
)
def test_b6_legacy_source_without_stamps(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, current: str, expected: str
) -> None:
    """B6 (b): unstamped history "A" then *current* → the current AIM without its tp id
    run, or the first AIM when the current one is only a run."""
    _source_aims(("A", None), (current, None))
    _, new = _accepted_successor(harness, monkeypatch)
    with Store() as store:
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == expected and successor.first_aim == "A"


def test_b6_chain_keeps_the_user_aim_set_in_the_middle_session() -> None:
    """B6 (c): A→B→C — the AIM the user set in B reaches C; B's own carried stamp lets a
    tool rewrite in B fall back to it too."""
    seed = continue_session._successor_aim
    reconcile = continue_session._reconcile_successor_aim
    with Store() as store:
        store.ensure("a", cwd="/repo")
        store.set_aim("a", "root goal", set_by=AIM_SET_BY_USER)
        for source, target in (("a", "b"), ("b", "c")):
            if source == "b":
                store.set_aim("b", "B goal", set_by=AIM_SET_BY_USER)
                store.set_aim("b", "B goal: tp#9", set_by=AIM_SET_BY_TOOL)
            hop = SimpleNamespace(source_session=source, target_session=target, source_aim="")
            text, set_by = seed(store, hop)
            store.create_draft(target, "/repo", text, aim_set_by=set_by)
            store.carry_first_aim(target, source)
            assert not reconcile(store, hop)
            if target == "b":
                assert store.latest_user_aim("b") == ("root goal", "user")
        leaf = store.get("c")
        assert leaf is not None
        assert leaf.aim == "B goal" and leaf.first_aim == "root goal"
        assert store.latest_user_aim("c") == ("B goal", "user")


def test_b6_reconcile_successor_aim_is_idempotent(harness: _Harness) -> None:
    """B6 (d): the user changes the source AIM after `start`; the first reconcile moves
    the successor to it, the second returns False and adds no history row."""
    tid = _opened_transfer(harness)
    with Store() as store:
        store.set_aim(SID, "changed after start", set_by=AIM_SET_BY_USER)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        reconcile = continue_session._reconcile_successor_aim
        assert reconcile(store, transfer)
        rows = store.count_aim_history(transfer.target_session)
        assert not reconcile(store, transfer)
        assert store.count_aim_history(transfer.target_session) == rows
        successor = store.get(transfer.target_session)
        assert successor is not None and successor.aim == "changed after start"


def _successor_stamps(new: str) -> list[tuple[str, str | None]]:
    with Store() as store:
        return [(r.aim, r.set_by) for r in store.list_aim_history(new)]


def _null_rows() -> int:
    with Store() as store:
        row = store.conn.execute(
            "SELECT COUNT(*) AS n FROM aim_history WHERE set_by IS NULL"
        ).fetchone()
    return int(row["n"])


@pytest.mark.parametrize(
    ("revisions", "expected"),
    [
        (
            (("A", AIM_SET_BY_LAUNCH), ("B", AIM_SET_BY_LAUNCH)),
            [("A", "launch"), ("B", "launch")],
        ),
        ((("A", None), ("B", None)), [("A", "relay"), ("B", "relay")]),
        ((("A", AIM_SET_BY_LAUNCH), ("B", AIM_SET_BY_TOOL)), [("A", "launch"), ("B", "tool")]),
    ],
    ids=["launch-only-source", "null-only-source", "tool-current-aim"],
)
def test_tp1991_successor_rows_carry_the_source_stamp(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    revisions: tuple[tuple[str, str | None], ...],
    expected: list[tuple[str, str | None]],
) -> None:
    """Without a ``user`` row the successor's rows take the matching source row's stamp;
    an unstamped source row becomes ``relay`` — never NULL."""
    _source_aims(*revisions)
    _, new = _accepted_successor(harness, monkeypatch)
    assert _successor_stamps(new) == expected


def test_tp1991_fallback_aims_are_stamped() -> None:
    """The recorded ``source_aim`` without a matching row → ``relay``; the generic pointer
    (ccc's own text) → ``tool``."""
    seed = continue_session._successor_aim
    with Store() as store:
        store.ensure("bare", cwd="/repo")
        recorded = SimpleNamespace(source_session="bare", source_aim="recorded at start")
        assert seed(store, recorded) == ("recorded at start", "relay")
        pointer = SimpleNamespace(source_session="bare0000-0000", source_aim="")
        assert seed(store, pointer) == (
            "continue the work handed over by session bare0000",
            "tool",
        )


def test_tp1991_accept_resync_keeps_the_resolved_stamp(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's AIM changes between ``start`` and ``accept`` (no ``user`` row): the
    re-synced successor row carries the stamp of the source row holding it."""
    _source_aims(("A", None))
    tid = _opened_transfer(harness)
    with Store() as store:
        store.set_aim(SID, "changed after start", set_by=AIM_SET_BY_LAUNCH)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _successor_stamps(new) == [("A", "relay"), ("changed after start", "launch")]


def test_tp1991_relay_round_trip_writes_no_null_row(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start → accept → duplicate accept on a stamped source: no NULL row anywhere in
    ``aim_history``, and the duplicate accept writes no AIM row at all."""
    assert _null_rows() == 0
    tid, new = _accepted_successor(harness, monkeypatch)
    assert _null_rows() == 0
    rows = _successor_stamps(new)
    assert rows and all(by for _aim, by in rows)
    assert cli.main(["continue-session", "accept", tid]) == 0  # the duplicate accept
    assert _successor_stamps(new) == rows
    assert _null_rows() == 0


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("exit 3\n", "exit 3"),
        ("echo not json\n", "not JSON"),
        ("echo '{\"ok\": false}'\n", '"ok": true'),
        ("head -c 70000 /dev/zero | tr '\\0' x\n", "exceeds"),
        ("sleep 5\n", "timed out"),
    ],
)
def test_a_failing_hook_leaves_the_transfer_opened(  # pylint: disable=too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    why: str,
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(
        monkeypatch,
        [_script(tmp_path, "bad.sh", body)],
        window=0,
        timeout=1 if why == "timed out" else 30,
    )
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert why in capsys.readouterr().err
    assert _state(tid) == "opened"
    with Store() as store:
        transfer = store.get_transfer(tid)
        source = store.get(SID)
    assert transfer is not None and why in transfer.failure
    assert source is not None and not source.handed_off_to


def test_accept_refuses_the_wrong_session_and_the_wrong_account(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from command_center import accounts

    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1  # still the SOURCE session
    assert "must run inside the successor" in capsys.readouterr().err
    _as_successor(monkeypatch, harness, tid)
    monkeypatch.setattr(accounts, "env_config_dir", lambda: str(harness.work))
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert "does not bill" in capsys.readouterr().err
    assert _state(tid) == "opened"
    assert cli.main(["continue-session", "accept", "t-missing"]) == 1


def _relay_state_dir() -> Path:
    path = Path(os.environ["CC_RELAY_STATE_DIR"])  # pinned under tmp_path by conftest
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_accept_writes_the_retired_marker_0600_and_finalize_keeps_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import relay_state

    base = _relay_state_dir()
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert not relay_state.retired_path(SID).exists()  # nothing before the accept event
    assert cli.main(["continue-session", "accept", tid]) == 0
    marker = base / "retired" / f"{SID}.json"
    body = json.loads(marker.read_text(encoding="utf-8"))
    assert body["transfer"] == tid and body["successor"] == new and body["at"] > 0
    assert oct(marker.stat().st_mode & 0o777) == "0o600"
    assert oct(marker.parent.stat().st_mode & 0o777) == "0o700"
    assert not [p for p in marker.parent.iterdir() if p.name != marker.name]  # no temp left
    # accept finalized at once; a duplicate accept re-finalizes and keeps the marker
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert json.loads(marker.read_text(encoding="utf-8")) == body


def test_finalize_writes_a_missing_retired_marker(harness: _Harness) -> None:
    from command_center.transfer_store import ACCEPTED

    base = _relay_state_dir()
    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)  # accepted before the marker existed
        transfer = store.get_transfer(tid)
    assert transfer is not None
    assert harness.start("-w", "0") == 0
    body = json.loads((base / "retired" / f"{SID}.json").read_text(encoding="utf-8"))
    assert body["transfer"] == tid and body["successor"] == transfer.target_session


def test_finalize_twice_keeps_the_same_close_token(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash before the finalized CAS re-runs finalize: the close token is never replaced."""
    from command_center.transfer_store import ACCEPTED

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        with monkeypatch.context() as patch:  # the first finalizer dies before its CAS
            patch.setattr(Store, "transition_transfer", lambda *_a, **_k: False)
            assert not continue_session.finalize(store, transfer)
        first = store.get(SID)
        assert first is not None and first.close_token and first.close_requested_at > 0
        assert store.claim_close(SID, first.close_token) > 0  # a closer holds it in flight
        assert continue_session.finalize(store, transfer)
        again = store.get(SID)
        assert again is not None and again.close_token == first.close_token
        assert again.close_requested_at == 0  # the in-flight claim was not re-armed
        assert _state(tid) == "finalized"


def test_b7_finalize_keeps_the_source_aim_and_its_history(harness: _Harness) -> None:
    """finalize never writes the source AIM: the handoff shows as handed_off + marker."""
    from command_center.models import handoff_marker
    from command_center.transfer_store import ACCEPTED

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        before = store.get(SID)
        assert before is not None
        history = [(r.aim, r.set_by) for r in store.list_aim_history(SID)]
        assert continue_session.finalize(store, transfer)
        source = store.get(SID)
        assert source is not None
        assert source.aim == before.aim == "tp#1 shipped"
        assert [(r.aim, r.set_by) for r in store.list_aim_history(SID)] == history
        target = transfer.target_session
        assert source.handed_off_to == target and source.status == "handed_off"
        assert handoff_marker(source) == f"⇢ {target[:8]}"
    assert _state(tid) == "finalized"


def test_no_retired_marker_without_the_relay_state_dir(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import relay_state

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _state(tid) == "finalized"
    assert not relay_state.state_dir().exists()  # inert: the hooks are not installed


def test_a_retired_marker_write_failure_never_blocks_accept(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import relay_state

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    _relay_state_dir()
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(relay_state, "write_retired", boom)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "retired marker" in capsys.readouterr().err
    assert _state(tid) == "finalized"


def _held_by(session_id: str) -> int:
    """A group *session_id* already holds by a path the arm-time refusal does not cover
    (a build before it): armed on a scratch session, then moved by hand."""
    with Store() as store:
        store.ensure("scratch-holder", cwd="/repo")
    gid = _arm_await("scratch-holder")
    with Store() as store:
        store.conn.execute("UPDATE await_groups SET session_id = ? WHERE id = ?", (session_id, gid))
        store.conn.commit()
    return gid


def test_a_failing_hook_moves_no_await_and_a_retry_moves_it_exactly_once(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    assert _group(gid).transfer_id == tid  # reserved by start, with the transfer
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "bad.sh", "exit 3\n")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    # 0, 10, 30, 70 s of a 420 s window: the attempt cap (4) ends it
    assert "after 4 attempts" in err and "still opened" in err
    assert _state(tid) == "opened"
    with Store() as store:
        failed = store.get_transfer(tid)
    assert failed is not None and failed.failure.startswith("hook:")
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (SID, tid)  # no rebind
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["next_steps"] == [
        f"await group {gid} (armed) now wakes this session (`ccc await -l` lists it)"
    ]
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (new, "")
    assert (group.config_dir, group.cwd, group.no_codex) == (str(harness.private), "/repo", True)
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0  # a retry after success
    assert "await group" not in capsys.readouterr().out
    with Store() as store:
        assert len(store.list_awaits(include_inactive=True)) == 1
        assert store.active_await(SID) is None
    assert _group(gid).updated_at == group.updated_at  # moved exactly once


def test_accept_refuses_before_any_hook_when_the_successor_holds_an_await(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    held = _held_by(new)
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {held}" in err and f"ccc await -d {held}" in err
    assert not log.exists()  # refused before any hook ran
    assert _state(tid) == "opened"
    assert (_group(gid).session_id, _group(gid).transfer_id) == (SID, tid)


def test_accept_rebinds_a_blocked_await(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gid = _arm_await(SID)
    with Store() as store:
        assert store.block_group(gid, "no viable source", 1, from_states=("armed",))
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    assert cli.main(["continue-session", "accept", tid]) == 0
    group = _group(gid)
    assert (group.state, group.session_id, group.blocked_reason) == (
        "blocked",
        new,
        "no viable source",
    )


# ------------------------------------------------------------------ late arms (D13 e-g)
def test_a_group_armed_after_start_is_reserved_at_arm_and_moves_on_accept(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)  # the source held no group at start
    gid = _arm_await(SID)  # OLD arms after start returned EXIT_WAITING
    assert _group(gid).transfer_id == tid  # reserved in the arm transaction
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["next_steps"] == [
        f"await group {gid} (armed) now wakes this session (`ccc await -l` lists it)"
    ]
    group = _group(gid)
    assert (group.session_id, group.config_dir, group.transfer_id) == (
        new,
        str(harness.private),
        "",
    )


def test_arming_the_pending_successor_or_the_retired_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from command_center.await_store import AwaitRefused

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with pytest.raises(AwaitRefused, match=f"accept {tid}"):
        _arm_await(new)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    assert cli.main(["continue-session", "accept", tid]) == 0
    with pytest.raises(AwaitRefused, match="handed off"):
        _arm_await(SID)
    gid = _arm_await(new)  # the successor owns the work now: it may wait
    with Store() as store:
        assert store.list_awaits(SID, include_inactive=True) == []
        assert [g.id for g, _ in store.list_awaits(new)] == [gid]


@pytest.mark.parametrize("reserved_at_arm", [True, False])
def test_a_late_arm_colliding_with_the_successors_group_refuses_before_any_hook(  # pylint: disable=too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reserved_at_arm: bool,
) -> None:
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    held = _held_by(new)
    late = _arm_await(SID)  # OLD arms after start
    if not reserved_at_arm:  # a group a build without the arm-time join left unreserved
        with Store() as store:
            store.conn.execute("UPDATE await_groups SET transfer_id = NULL WHERE id = ?", (late,))
            store.conn.commit()
    owner = tmp_path / "owner"  # what a real hook (ticket ownership) would move
    hook = _script(tmp_path, "own.sh", f"echo {new} > {owner}\necho '{{\"ok\": true}}'\n")
    _hooks(monkeypatch, [hook])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {held}" in err and f"ccc await -d {held}" in err
    assert "no hook ran" in err
    assert not owner.exists()  # ownership unchanged: the hook never ran
    assert _state(tid) == "opened"
    group = _group(late)
    assert (group.session_id, group.transfer_id) == (SID, tid if reserved_at_arm else "")
    assert _group(held).session_id == new


def test_a_fresh_delivery_refuses_accept_retryably(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time

    gid = _arm_await(SID)
    event: dict[str, Any] = {"event_id": "e", "payload": "{}", "remote_epoch": 1, "watermark": "w"}
    with Store() as store:
        src = store.lease_due_sources(1_800_000_120)[0][0]
        token = store.fire_group(gid, src.id, src.lease_token, now=1_800_000_120, **event)
        assert token and store.mark_delivering(gid, token, int(time.time()))  # resuming OLD
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {gid} is being delivered" in err and "run accept again" in err
    assert not log.exists() and _state(tid) == "opened"
    assert (_group(gid).state, _group(gid).session_id) == ("delivering", SID)
    with Store() as store:  # the delivery never finished: it ages past the stale limit
        store.conn.execute(
            "UPDATE await_groups SET updated_at = updated_at - ? WHERE id = ?", (15 * 60, gid)
        )
        store.conn.commit()
    assert cli.main(["continue-session", "accept", tid]) == 0  # the retry goes through
    group = _group(gid)
    assert (group.state, group.session_id) == ("fired", new)
    assert group.delivery_token != token
    assert log.exists()


def test_status_names_the_recovery_step(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["state"] == "opened" and "relaunches it" in data["recovery"]
    assert cli.main(["continue-session", "status", "-s", SID]) == 0
    out = capsys.readouterr().out
    assert tid in out and "next:" in out
    assert cli.main(["continue-session", "status", "t-missing"]) == 1


SRC_TAB, NEW_TAB, OTHER_TAB = "tty-ttys040-tsrc", "tty-ttys041-tnew", "tty-ttys042-tother"


def _tabs(new: str, *, source_open: bool = True) -> None:
    """The source showed 🟪 (its tab still open, or closed and swept); the successor's tab
    holds its provisional 🔺."""
    from titlestub import hold, tab_row

    with Store() as store:
        if source_open:
            tab_row(store, SID, SRC_TAB, badge="🟪", tty="/dev/ttys040")
        else:
            store.update_fields(SID, tab_badge="🟪", tab_badge_gen=SRC_TAB)
        store.clear_draft(new)  # the launch claimed the draft
        tab_row(store, new, NEW_TAB)
    hold(NEW_TAB, "🔺")


def _inherits(new: str) -> list[tuple[str, str]]:
    from titlestub import inherits

    with Store() as store:
        return inherits(store, new)


@pytest.mark.parametrize("auto", [False, True])
def test_accept_gives_the_successor_tab_the_source_badge_once(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    auto: bool,
) -> None:
    """Manual and first-prompt accept: the successor's tab switches once from its own badge
    to the source's; the still-open (e.g. capped) source tab shares it; a repeat accept
    repaints nothing."""
    from titlestub import osc_writes, titles

    from command_center import hooks, tabsymbol

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _tabs(new)
    _hooks(monkeypatch)
    writes = osc_writes(monkeypatch)
    if auto:
        with Store() as store:
            job = store.get(new)
        assert job is not None and job.prompt
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        payload = {"session_id": new, "cwd": "/repo", "prompt": job.prompt}
        assert hooks.handle_user_prompt(payload) == 0
    else:
        assert cli.main(["continue-session", "accept", tid]) == 0
    assert _state(tid) == "finalized"
    assert _inherits(new) == [("applied", NEW_TAB)]
    assert tabsymbol.read(NEW_TAB) == "🟪" and tabsymbol.read(SRC_TAB) == "🟪"
    assert [t.split(" ")[0] for t in titles(writes)] == ["🟪"]
    with Store() as store:
        successor = store.get(new)
    assert successor is not None and successor.tab_badge == "🟪"
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", new)
    assert cli.main(["continue-session", "accept", tid]) == 0  # repeat delivery
    assert len(titles(writes)) == 1 and _inherits(new) == [("applied", NEW_TAB)]


def test_an_unrelated_holder_keeps_the_badge_and_the_successor_settles_distinct(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's tab is closed and another live tab took 🟪 since: it keeps its claim,
    the successor keeps its own badge."""
    from titlestub import hold, osc_writes

    from command_center import tabsymbol

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _tabs(new, source_open=False)
    hold(OTHER_TAB, "🟪")
    _hooks(monkeypatch)
    osc_writes(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _inherits(new) == [("distinct", NEW_TAB)]
    assert tabsymbol.read(OTHER_TAB) == "🟪" and tabsymbol.read(NEW_TAB) == "🔺"


def test_a_refused_accept_stages_no_badge_and_a_raising_badge_step_changes_nothing(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import tabsymbol

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _tabs(new)
    _hooks(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)  # not the successor: refused
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert _inherits(new) == []

    def boom(*_a: object) -> None:
        raise RuntimeError("badge cache on fire")

    monkeypatch.setattr(tabsymbol, "apply_inherit", boom)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", new)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _state(tid) == "finalized"
    assert _inherits(new) == [("pending", NEW_TAB)]  # the next tab sync applies it
