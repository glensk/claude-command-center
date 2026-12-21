"""``ccc send -s ID -j``: refusals, revalidation, correlation and the stdin-only contract."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from bridgestub import (
    SID,
    TAB,
    World,
    ask,
    enqueue,
    question,
    run_cli,
    task_notice,
    turn_end,
    user,
)

from command_center import bridge_delivery
from command_center.adapters import claude_bridge as cb
from command_center.adapters.claude_agents import AgentEntry
from command_center.bridge_store import Delivery
from command_center.snapshot import PsTimedOut
from command_center.store import Store


def _send(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str
) -> tuple[int, dict[str, Any] | None, str]:
    return run_cli(monkeypatch, capsys, world, ["send", "-s", SID, "-j"], stdin=text)


def _deliveries(world: World) -> list[Any]:
    with Store(world.db) as store:
        return store.deliveries_for(SID)


def _idle_world(tmp_path: Path, **kw: Any) -> World:
    world = World(tmp_path, **kw)
    world.write(user("earlier"), *turn_end())
    return world


def test_idle_send_expects_and_matches_a_user_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    size_before = world.transcript.stat().st_size
    world.on_text = lambda w, text: w.write(task_notice(), user(text))
    code, env, _err = _send(world, monkeypatch, capsys, "print hello\nand  more\t!")
    assert code == 0 and env is not None and env["ok"] is True
    data = env["data"]
    assert data["outcome"] == "accepted" and data["channel"] == "python-api"
    assert world.texts == ["print hello\nand  more\t!"]
    (d,) = _deliveries(world)
    assert d.delivery_id == data["delivery_id"]
    assert d.state == "accepted" and d.matched_kind == "user" and d.expected == "user"
    assert d.anchor_offset == size_before and d.matched_offset >= size_before
    assert d.transcript_inode == world.transcript.stat().st_ino


def test_busy_send_expects_an_enqueue_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, status="busy")
    world.write(user("long job"))
    world.on_text = lambda w, text: w.write(enqueue(text))
    code, env, _err = _send(world, monkeypatch, capsys, "and then this")
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (d,) = _deliveries(world)
    assert d.expected == "queue-operation/enqueue"
    assert d.matched_kind == "queue-operation/enqueue"


def test_shell_status_is_busy_and_expects_an_enqueue_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Registry ``shell`` (a shell tool running) is mid-turn: queue, never refuse."""
    world = World(tmp_path, status="shell")
    world.write(user("run the suite"))
    world.on_text = lambda w, text: w.write(enqueue(text))
    code, env, _err = _send(world, monkeypatch, capsys, "after that, lint")
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (d,) = _deliveries(world)
    assert d.expected == "queue-operation/enqueue" and d.status_at_send == "busy"
    assert d.matched_kind == "queue-operation/enqueue"


def test_background_job_without_a_worker_is_refused_as_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A job only ``claude agents`` lists (no registry entry) is background, not 'not running'."""
    world = _idle_world(tmp_path, registered=False)
    world.agents = [AgentEntry(config_dir=str(world.config_dir), session_id=SID, kind="background")]
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "background"
    assert not world.texts and _deliveries(world) == []


@pytest.mark.parametrize(
    ("status", "kind", "code"),
    [
        ("waiting", "interactive", "waiting"),
        ("blocked", "interactive", "blocked"),
        ("idle", "bg", "background"),
        ("shell", "bg", "background"),
        ("weird", "interactive", "unknown_status"),
    ],
)
def test_refused_states_type_nothing(  # pylint: disable=too-many-positional-arguments
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    kind: str,
    code: str,
) -> None:
    world = _idle_world(tmp_path, status=status, kind=kind)
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["ok"] is False
    assert env["error"]["code"] == code and env["data"] is None
    assert not world.texts and _deliveries(world) == []


@pytest.mark.parametrize("status", ["waiting", "idle"])
def test_pending_picker_refuses_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    world = World(tmp_path, status=status)
    world.write(user("go"), ask("toolu_1", [question("Colour?", ["red", "blue"])]))
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "picker_pending"
    assert not world.texts


def test_not_running_session_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path, registered=False)
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "not_running"
    world = _idle_world(tmp_path / "b", alive=False)
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "not_running"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"tab_tty": "/dev/ttys099"}, "stale_tab"),
        ({"job_pid": 9999}, "foreground_not_claude"),
        ({"tab_reachable": False}, "iterm_unreachable"),
    ],
)
def test_stale_or_foreign_tab_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    code: str,
) -> None:
    world = _idle_world(tmp_path, **change)
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == code
    assert not world.texts


def test_unreadable_ps_table_refuses_ps_unreadable_after_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # tp#1868: a timed-out ps (read_ps answers PsTimedOut) is unknown, never "no tty"
    # (stale_tab); tab_for refuses at once, so a send under load pays ONE full table read.
    world = _idle_world(tmp_path, ps_queue=[PsTimedOut()])
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "ps_unreadable"
    assert "timed out" in env["error"]["message"]
    assert not world.texts and world.ps_reads == 1


def test_ps_unreadable_at_the_revalidation_is_not_stale_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.ps_queue = [world.table(), PsTimedOut()]  # revalidate's read times out
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "ps_unreadable"
    assert not world.texts and world.ps_reads == 2


def test_failed_ps_keeps_stale_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # tp#1868 B5: a ps that FAILS (OSError / non-zero exit: a plain {}) is not load — a
    # held ps_unreadable would hold forever; the send keeps the pre-tp#1868 stale_tab.
    world = _idle_world(tmp_path, ps_queue=[{}, {}])
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "stale_tab"
    assert "no tty for pid" in env["error"]["message"]
    assert not world.texts and world.ps_reads == 2


@pytest.mark.parametrize(
    ("cost", "reads", "code"),
    [
        (13.0, 1, "ps_unreadable"),  # 13 s gone before revalidate's read: no second read
        (7.0, 2, "ps_unreadable"),  # the read itself ended at 14 s: still nothing typed
        (5.0, 2, ""),  # 10 s: within the 12 s budget, delivered
    ],
)
def test_send_budget_refuses_a_slow_ps_before_decides_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    cost: float,
    reads: int,
    code: str,
) -> None:
    # tp#1868 B5: revalidate types only when its ps read starts AND ends within 12 s of
    # the send's start, so a refusal lands before decide's 30 s `ccc send` timeout.
    world = _idle_world(tmp_path, ps_cost=cost)
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert env is not None and world.ps_reads == reads
    if code:
        assert rc == 1 and env["error"]["code"] == code and not world.texts
        assert "budget spent" in env["error"]["message"]
    else:
        assert world.texts


def test_readable_table_without_the_pid_stays_stale_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A READABLE table that lacks the pid is a definite answer: stale_tab as before.
    world = _idle_world(tmp_path)
    without = {pid: row for pid, row in world.table().items() if pid == 1}
    world.ps_queue = [without, without]
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "stale_tab"
    assert "no tty for pid" in env["error"]["message"] and not world.texts


def test_child_of_claude_in_the_foreground_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bridgestub import PID

    world = _idle_world(tmp_path, job_pid=PID + 1)
    world.on_text = lambda w, text: w.write(user(text))
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 0 and env is not None and env["data"]["outcome"] == "accepted"


@pytest.mark.parametrize("stored", ["", "w9t9p9:DEAD-BEEF-0000"])
def test_missing_or_wrong_stored_tab_is_resolved_by_tty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stored: str,
) -> None:
    # S-IDENT: the ONE iTerm session on the registry pid's tty is the tab.
    world = _idle_world(tmp_path, other_panes=[("DEAD-BEEF-0000", "/dev/ttys077")])
    with Store(world.db) as store:
        store.update_fields(SID, iterm_session_id=stored)
    world.on_text = lambda w, text: w.write(user(text))
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 0 and env is not None and env["data"]["outcome"] == "accepted"
    assert world.texts == ["hello"]
    (d,) = _deliveries(world)
    assert d.iterm_session_id.rsplit(":", maxsplit=1)[-1] == TAB.rsplit(":", maxsplit=1)[-1]


def test_no_tab_known_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path, tab_listed=False)
    with Store(world.db) as store:
        store.update_fields(SID, iterm_session_id="")
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["error"]["code"] == "no_tab"
    assert not world.texts


def test_fresh_session_without_a_transcript_anchors_at_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # S-SEND: a fresh session writes its transcript only with the first prompt, at
    # <config>/projects/<cwd, non-alphanumerics → '-'>/<id>.jsonl.
    world = World(tmp_path)
    world.transcript.unlink()
    world.transcript.parent.rmdir()
    world.transcript_resolves_missing = True
    expected = world.config_dir / "projects" / "-repo" / f"{SID}.jsonl"
    assert expected == world.transcript

    def first_prompt(w: World, text: str) -> None:
        w.transcript.parent.mkdir(parents=True)
        w.write(user(text))

    world.on_text = first_prompt
    rc, env, _err = _send(world, monkeypatch, capsys, "hello fresh")
    assert rc == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (d,) = _deliveries(world)
    assert d.transcript_path == str(expected) and d.anchor_offset == 0
    assert d.transcript_inode == world.transcript.stat().st_ino  # pinned on acceptance


def test_fresh_session_whose_transcript_never_appears_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path)
    world.transcript.unlink()
    world.transcript_resolves_missing = True
    rc, env, _err = _send(world, monkeypatch, capsys, "hello fresh")
    assert rc == 1 and env is not None and env["error"]["code"] == "delivery_unknown"
    (d,) = _deliveries(world)
    assert d.transcript_inode == 0 and d.state == "unknown"


def test_project_dir_name_replaces_every_non_alphanumeric() -> None:
    assert cb.project_dir_name("/private/tmp/bridge-scratch") == "-private-tmp-bridge-scratch"
    assert cb.project_dir_name("/Users/a/my_repo.v2") == "-Users-a-my-repo-v2"
    path = cb.expected_transcript_path("/cfg", "/private/tmp/bridge-scratch", SID)
    assert path == Path("/cfg/projects/-private-tmp-bridge-scratch") / f"{SID}.jsonl"


def test_partial_paste_is_unknown_with_the_delivery_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.send_result = ("", "partial")
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["ok"] is False
    assert env["error"]["code"] == "delivery_unknown"
    assert env["data"]["outcome"] == "unknown" and env["data"]["delivery_id"]
    (d,) = _deliveries(world)
    assert d.state == "unknown" and d.reason == "partial_paste"
    assert world.mono >= 8.0  # waited the whole correlation window, never re-sent
    assert len(world.texts) == 1


def test_nothing_sent_is_failed_and_raises_one_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.send_result = ("", "none")
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None
    assert env["error"]["code"] == "delivery_failed" and env["data"]["outcome"] == "failed"
    (d,) = _deliveries(world)
    assert d.state == "failed" and d.outcome == "failed" and d.reason == "nothing_sent"
    with Store(world.db) as store:
        events = store.events_after(0)
    assert [e.kind for e in events] == ["delivery_failed"]


def test_no_matching_record_within_eight_seconds_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user("something else"), task_notice())
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert rc == 1 and env is not None and env["data"]["outcome"] == "unknown"
    (d,) = _deliveries(world)
    assert d.reason == "no_matching_record"


def test_slow_send_still_gets_the_full_correlation_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A send that took 20 s under load (the launcher's longer drive bound) and whose
    record lands right after is ``accepted``: the window starts when the send returns,
    not when it was called (the old deadline had already passed: ``unknown``)."""
    world = _idle_world(tmp_path)
    pending: list[str] = []

    def slow_send(w: World, text: str) -> None:
        w.mono += 20.0
        pending.append(text)

    def sleep(seconds: float) -> None:
        world.mono += seconds
        if pending:
            world.write(user(pending.pop()))

    world.on_text = slow_send
    monkeypatch.setattr(world, "sleep", sleep)
    code, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted", env
    (d,) = _deliveries(world)
    assert d.state == "accepted"


#: The tp#1785 canary3 message (2026-11-07 11:14): the record began with a stray ``y``.
CANARY3 = (
    "Run exactly this one command and nothing else: CLAUDE_EFFORT=none decide ask -f "
    "/tmp/tp1785-canary3/q.json -j -C\nThen reply only with: OK, canary asked (and the qid "
    "it printed).\n"
)


def test_stray_character_before_the_paste_is_still_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1836: a byte already in the composer is glued to the paste (``yRun …``); the
    delivery is accepted and says so, it is not reported ``delivery_unknown``."""
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user("y" + text))
    code, env, _err = _send(world, monkeypatch, capsys, CANARY3)
    assert code == 0 and env is not None and env["ok"] is True, env
    assert env["data"]["outcome"] == "accepted" and env["data"]["stray_prefix"] == "y"
    assert world.texts == [CANARY3]  # ccc itself typed only the message
    (d,) = _deliveries(world)
    assert d.state == "accepted" and d.reason == "stray_prefix" and d.matched_kind == "user"


def test_exact_match_reports_no_stray_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    code, env, _err = _send(world, monkeypatch, capsys, CANARY3)
    assert code == 0 and env is not None and "stray_prefix" not in env["data"]
    (d,) = _deliveries(world)
    assert d.reason == ""


def test_stray_prefix_in_a_wrapped_busy_enqueue_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, status="busy")
    world.write(user("long job"))
    world.on_text = lambda w, text: w.write(enqueue("~" + text))
    code, env, _err = _send(world, monkeypatch, capsys, CANARY3)
    assert code == 0 and env is not None and env["data"]["stray_prefix"] == "~"
    (d,) = _deliveries(world)
    assert d.matched_kind == "queue-operation/enqueue"


@pytest.mark.parametrize(
    ("record", "text"),
    [
        ("yes", "es"),  # a short message is only ever matched exactly
        ("y" + "short message.", "short message."),  # 14 < STRAY_MIN_LEN
        ("y " + CANARY3, CANARY3),  # a separate word is somebody typing, not a stray byte
        ("abc" + CANARY3, CANARY3),  # longer than STRAY_PREFIX_MAX
        ("\x07" + CANARY3, CANARY3),  # a non-printable head
        ("y" + CANARY3 + "!", CANARY3),  # the message must be the whole rest
        (CANARY3[1:], CANARY3),  # a missing first character is not a stray one
    ],
)
def test_loose_lookalikes_are_not_accepted(  # pylint: disable=too-many-positional-arguments
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: str,
    text: str,
) -> None:
    world = _idle_world(tmp_path)
    world.on_text = lambda w, _text: w.write(user(record))
    rc, env, _err = _send(world, monkeypatch, capsys, text)
    assert rc == 1 and env is not None and env["error"]["code"] == "delivery_unknown", env
    (d,) = _deliveries(world)
    assert d.reason == "no_matching_record"


def test_stray_prefix_reports_exact_stray_or_none() -> None:
    d = _delivery_for(CANARY3)
    assert bridge_delivery.stray_prefix(d, CANARY3) == ""
    assert bridge_delivery.stray_prefix(d, "y" + CANARY3) == "y"
    assert bridge_delivery.stray_prefix(d, "$y" + CANARY3) == "$y"
    assert bridge_delivery.stray_prefix(d, _pasted("y" + CANARY3.strip())) == "y"
    assert bridge_delivery.stray_prefix(d, "other text that is long enough") is None


def _delivery_for(text: str) -> Delivery:
    return Delivery(
        delivery_id="d1",
        session_id=SID,
        kind="send",
        iterm_session_id=TAB,
        config_dir="",
        pid=1,
        transcript_path="",
        transcript_inode=0,
        anchor_offset=0,
        content_sha=cb.text_sha(text),
        alt_sha="",
        expected="user",
        status_at_send="idle",
        state="sending",
        created_at=0,
        updated_at=0,
    )


def _pasted(text: str, paste_id: str = "2f43") -> str:
    """*text* as Claude Code records a long bracketed paste (2.1.299, tp#1054)."""
    return f'\n\n<pasted_content id="{paste_id}">\n{text}\n</pasted_content id="{paste_id}">\n'


def test_busy_send_recorded_as_a_wrapped_user_record_correlates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1054: a busy target ended its turn before the paste and recorded it as a
    ``user`` record wrapped in ``<pasted_content>`` — the delivery is still accepted."""
    world = World(tmp_path, status="busy")
    world.write(user("long job"))
    world.on_text = lambda w, text: w.write(*turn_end(), user(_pasted(text)))
    message = "RELAY (from the owner): wrap up.\n\n(1) start no new work.\n(2) reply DRAINED."
    code, env, _err = _send(world, monkeypatch, capsys, message)
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (d,) = _deliveries(world)
    assert d.expected == "queue-operation/enqueue" and d.matched_kind == "user"


def test_wrapped_enqueue_record_correlates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, status="busy")
    world.write(user("long job"))
    world.on_text = lambda w, text: w.write(enqueue(_pasted(text, "fa5b")))
    code, env, _err = _send(world, monkeypatch, capsys, "line one\nline two\nline three")
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (d,) = _deliveries(world)
    assert d.matched_kind == "queue-operation/enqueue"


def test_wrapped_record_of_another_text_does_not_correlate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user(_pasted("something else")))
    rc, env, _err = _send(world, monkeypatch, capsys, "hello\nworld")
    assert rc == 1 and env is not None and env["data"]["outcome"] == "unknown"


def test_unwrap_pastes_restores_the_pasted_text() -> None:
    wrapped = "see ```" + _pasted("a\n\nb") + "``` and" + _pasted("c", "x1")
    assert cb.unwrap_pastes(wrapped) == "see ```\n\na\n\nb\n``` and\n\nc\n"
    assert cb.unwrap_pastes("<pasted_content>\nbare\n</pasted_content>") == "bare"
    mismatched = '<pasted_content id="a">\nx\n</pasted_content id="b">'
    assert cb.unwrap_pastes(mismatched) == mismatched
    assert cb.unwrap_pastes("no paste") == "no paste"


def test_applescript_one_line_form_still_correlates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.send_result = ("applescript", "sent")
    world.on_text = lambda w, text: w.write(user(" ".join(text.split("\n"))))
    rc, env, _err = _send(world, monkeypatch, capsys, "line one\nline two")
    assert rc == 0 and env is not None
    assert env["data"] == {
        "delivery_id": env["data"]["delivery_id"],
        "outcome": "accepted",
        "channel": "applescript",
    }


@pytest.mark.parametrize(
    "text",
    ["esc \x1b here", "paste end \x1b[201~ injected", "nul \x00", "cr \r", "c1 \x9b", "del \x7f"],
)
def test_control_characters_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str,
) -> None:
    world = _idle_world(tmp_path)
    rc, env, _err = _send(world, monkeypatch, capsys, text)
    assert rc == 2 and env is not None and env["error"]["code"] == "control_characters"
    assert not world.texts and _deliveries(world) == []


def test_too_long_and_empty_messages_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    rc, env, _err = _send(world, monkeypatch, capsys, "x" * 4001)
    assert rc == 2 and env is not None and env["error"]["code"] == "message_too_long"
    rc, env, _err = _send(world, monkeypatch, capsys, " \n\t")
    assert rc == 2 and env is not None and env["error"]["code"] == "empty_message"
    assert not world.texts


def test_message_is_never_taken_from_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    rc, _env, _err = run_cli(
        monkeypatch, capsys, world, ["send", "-s", SID, "-j", "hello"], stdin=""
    )
    assert rc == 2 and not world.texts


def test_a_terminal_on_stdin_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import sys

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    world = _idle_world(tmp_path)
    monkeypatch.setattr(sys, "stdin", _Tty("hello"))
    rc, env, _err = run_cli(monkeypatch, capsys, world, ["send", "-s", SID, "-j"])
    assert rc == 2 and env is not None and env["error"]["code"] == "stdin_required"


def test_per_tab_lock_refuses_a_concurrent_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    lock_dir = world.tmp / "ccc" / "locks"
    lock_dir.mkdir(parents=True)
    uuid = TAB.rsplit(":", maxsplit=1)[-1].upper()
    fd = os.open(lock_dir / f"tab-{uuid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        rc, env, _err = _send(world, monkeypatch, capsys, "hello")
    finally:
        os.close(fd)
    assert rc == 1 and env is not None and env["error"]["code"] == "tab_locked"
    assert not world.texts
    world.on_text = lambda w, text: w.write(user(text))
    rc, env, _err = _send(world, monkeypatch, capsys, "hello")  # released → goes through
    assert rc == 0


def test_lock_file_is_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))
    _send(world, monkeypatch, capsys, "hello")
    (lock,) = (world.tmp / "ccc" / "locks").iterdir()
    assert lock.stat().st_mode & 0o777 == 0o600


# ------------------------------------------------------------- input ledger (tp#2170 P1)
def _input_rows(world: World) -> list[dict[str, Any]]:
    """Every ``inputs`` row (the tp#2170 ledger) of the world's store, every column."""
    with Store(world.db) as store:
        cur = store.conn.execute("SELECT * FROM inputs ORDER BY rowid")
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _offset_of(path: Path, uuid: str) -> int:
    """The byte offset of the transcript line carrying *uuid*."""
    offset = 0
    for line in path.read_bytes().splitlines(keepends=True):
        if uuid.encode() in line:
            return offset
        offset += len(line)
    raise AssertionError(f"no line with uuid {uuid}")


#: A message whose text must never show up in a ledger column or a log line.
LEDGER_TEXT = "ledger canary: deploy the quokka build"


def test_ledger_send_accepted_copies_the_consuming_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1: one ``send`` / ``caller`` row carrying the delivery id; an accepted send copies
    the consuming record's offset and uuid; no column or log line carries the text."""
    from command_center.input_ledger import content_sha

    world = _idle_world(tmp_path)
    written: list[dict[str, Any]] = []

    def _claude(w: World, text: str) -> None:
        written.append(user(text))
        w.write(task_notice(), written[-1])

    world.on_text = _claude
    code, env, err = _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (row,) = _input_rows(world)
    (d,) = _deliveries(world)
    assert (row["kind"], row["origin"], row["state"]) == ("send", "caller", "matched")
    assert row["session_id"] == SID and row["delivery_id"] == d.delivery_id
    assert row["content_sha"] == content_sha(LEDGER_TEXT) and row["alt_sha"] == ""
    assert row["line_uuid"] == written[0]["uuid"] and row["line_kind"] == "user"
    assert row["line_offset"] == _offset_of(world.transcript, written[0]["uuid"])
    assert row["line_offset"] == d.matched_offset and row["stray_len"] == 0
    assert row["transcript_path"] == str(world.transcript)
    for blob in [*map(str, row.values()), err, str(env)]:
        assert "quokka" not in blob


def test_ledger_send_row_exists_before_the_first_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Write-ahead: the ``pending`` row is in the store when the sender is called."""
    world = _idle_world(tmp_path)
    seen: list[list[str]] = []

    def _claude(w: World, text: str) -> None:
        seen.append([str(r["state"]) for r in _input_rows(w)])
        w.write(user(text))

    world.on_text = _claude
    _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert seen == [["pending"]]


def test_ledger_send_nothing_typed_is_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1: a sender state ``none`` marks the row ``failed`` (reason code, no text)."""
    world = _idle_world(tmp_path)
    world.send_result = ("", "none")
    rc, _env, err = _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert rc == 1
    (row,) = _input_rows(world)
    assert (row["kind"], row["state"], row["reason"]) == ("send", "failed", "not_typed")
    assert row["line_uuid"] == "" and row["line_offset"] == -1
    assert "quokka" not in err and not any("quokka" in str(v) for v in row.values())


def test_ledger_send_unknown_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A send without a matching record (or a partial paste) leaves the row ``pending``."""
    world = _idle_world(tmp_path)
    world.send_result = ("", "partial")
    rc, _env, _err = _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert rc == 1
    (row,) = _input_rows(world)
    assert (row["state"], row["line_uuid"]) == ("pending", "")


def test_ledger_busy_send_enqueue_leaves_the_row_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An ``enqueue`` carries no uuid: the row waits for its consumer (the daemon matcher)."""
    world = World(tmp_path, status="busy")
    world.write(user("long job"))
    world.on_text = lambda w, text: w.write(enqueue(text))
    code, env, _err = _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted"
    (row,) = _input_rows(world)
    assert (row["kind"], row["state"], row["line_uuid"]) == ("send", "pending", "")


# ------------------------------------------------------- the sender's write (tp#3135 B10)
def _race_first_assign(
    monkeypatch: pytest.MonkeyPatch, world: World, peer_write: Callable[[Store, Delivery], None]
) -> list[int]:
    """The sender's matcher, raced: right after its FIRST snapshot read a peer connection
    runs ``peer_write(peer_store, sending_row)``; returns the call counter."""
    from command_center import bridge_send

    real = bridge_send.assign
    calls: list[int] = []

    def _assign(
        deliveries: list[Delivery], located: list[cb.Located]
    ) -> dict[str, bridge_delivery.Assignment]:
        calls.append(len(calls))
        if len(calls) == 1:
            mine = next(d for d in deliveries if d.state == "sending")
            with Store(world.db) as peer:
                peer_write(peer, mine)
        return real(deliveries, located)

    monkeypatch.setattr(bridge_send, "assign", _assign)
    return calls


def test_sender_losing_its_snapshot_re_correlates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """E2: a peer changed the session's deliveries between the sender's scan and its
    write; the write is refused and the sender scans again inside its deadline."""
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))

    def _peer(peer: Store, mine: Delivery) -> None:
        peer.insert_delivery(
            Delivery(
                delivery_id="d-peer",
                session_id=SID,
                transcript_path=mine.transcript_path,
                transcript_inode=mine.transcript_inode,
                content_sha="0" * 64,
                state="failed",
                created_at=world.clock_ms,
            )
        )

    calls = _race_first_assign(monkeypatch, world, _peer)
    code, env, _err = _send(world, monkeypatch, capsys, "hello")
    assert code == 0 and env is not None and env["data"]["outcome"] == "accepted", env
    assert len(calls) == 2  # the first plan was discarded, the second one landed
    mine = next(d for d in _deliveries(world) if d.delivery_id != "d-peer")
    assert mine.state == "accepted" and mine.matched_offset >= 0


def test_sender_never_reports_accepted_over_another_writers_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """O3: a peer settled the row while the sender correlated; the sender reports that
    verdict instead of ``accepted`` and does not mark the input ledger matched."""
    world = _idle_world(tmp_path)
    world.on_text = lambda w, text: w.write(user(text))

    def _peer(peer: Store, mine: Delivery) -> None:
        assert bridge_delivery.finish(peer, mine, "failed", "process_exited", world.clock_ms)

    _race_first_assign(monkeypatch, world, _peer)
    code, env, _err = _send(world, monkeypatch, capsys, LEDGER_TEXT)
    assert code == 1 and env is not None and env["ok"] is False, env
    assert env["error"]["code"] == "delivery_failed" and env["data"]["outcome"] == "failed"
    (d,) = _deliveries(world)
    assert d.state == "failed" and d.reason == "process_exited"
    (row,) = _input_rows(world)
    assert row["state"] == "pending"
