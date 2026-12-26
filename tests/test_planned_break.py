"""``continue-session start -b``: the guards of a planned-break handoff (tp#3656)."""

# pylint: disable=too-many-lines  # one guard, one module

from __future__ import annotations

import contextlib
import io
import json
import stat
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _as_successor,
    _Harness,
    _hooks,
    _ok_hook,
    _only_transfer,
    _transfers,
    _World,
)
from scrubstub import DUMMY_VALUE, PLACEHOLDER, stub_scrubber

from command_center import (
    cli,
    config,
    continue_session,
    handoff_doc,
    handoff_facts,
    hooks,
    input_ledger,
    last_reply,
    late_messages,
    planned_break,
    terminal,
)
from command_center.adapters import claude as claude_adapter
from command_center.bridge_target import DraftCheck
from command_center.snapshot import PsFailed, PsRow
from command_center.store import Store

ANCHOR = "anchor-1"
STOP = "Stop hook feedback:\nrun: ccc continue-session start -A x -b -D 30 -f /tmp/h.md"


def _user(text: str, uuid: str = "u", **extra: Any) -> dict[str, Any]:
    return {"type": "user", "uuid": uuid, "message": {"content": text}, **extra}


def _block(uuid: str = ANCHOR, text: str = STOP) -> dict[str, Any]:
    return _user(text, uuid, isMeta=True)


def _tool(name: str, use_id: str = "t1", **params: Any) -> dict[str, Any]:
    use = {"type": "tool_use", "id": use_id, "name": name, "input": params}
    return {"type": "assistant", "message": {"content": [use]}}


def _launched(use_id: str, task: str = "b1") -> dict[str, Any]:
    result = {"type": "tool_result", "tool_use_id": use_id, "content": "ok"}
    return {
        "type": "user",
        "message": {"content": [result]},
        "toolUseResult": {"backgroundTaskId": task},
    }


def _queue(operation: str, content: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"type": "queue-operation", "operation": operation}
    return row if content is None else {**row, "content": content}


def _delivered(mode: str, kind: str | None) -> dict[str, Any]:
    origin = {"kind": kind} if kind else None
    held = {"type": "queued_command", "commandMode": mode, "origin": origin, "prompt": "x"}
    return {"type": "attachment", "attachment": held}


def _absorbed(text: str) -> dict[str, Any]:
    """The delivery of a queued message while a turn runs."""
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}


def _gone(text: str) -> list[dict[str, Any]]:
    return [_queue("remove", text), _absorbed(text)]


def _turn(text: str) -> list[dict[str, Any]]:
    """A message that starts a turn of its own: queued, taken, delivered."""
    return [_queue("enqueue", text), _queue("dequeue"), _user(text)]


def _said(text: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


HOP = ' hop-chain="0a1b"'


def _peer(text: str, extra: str = "") -> str:
    """A message from another session as the queue holds it."""
    tag = f'<cross-session-message from="uds:/tmp/s.sock"{extra} from-name="other">'
    return f"{tag}\n{text}\n</cross-session-message>"


def _from_peer(text: str) -> dict[str, Any]:
    """The delivery of a message from another session: a line before it, advice after it."""
    tail = "\n\nThis came from another session." if text.startswith("<") else ""
    head = "Another Claude session sent a message:\n"
    return _user(f"{head}{text}{tail}", isMeta=True, origin={"kind": "peer"})


NOTICE = "<task-notification>\n<task-id>b1</task-id>"
MACHINE: dict[str, Any] = {
    "turnOrigin": "task_notification",
    "origin": {"kind": "task-notification"},
}

#: What a session writes itself between the Stop block and the accept (shortened real rows).
OWN_ROWS: list[dict[str, Any]] = [
    {
        "type": "attachment",
        "attachment": {"type": "hook_blocking_error", "hookEvent": "Stop", "blockingError": {}},
    },
    {
        "type": "attachment",
        "attachment": {"type": "hook_success", "hookEvent": "Stop", "content": "ok"},
    },
    {"type": "system", "subtype": "stop_hook_summary", "hookCount": 13},
    {"type": "api-request-blob", "hash": "h", "message": {"role": "user", "content": []}},
    {"type": "call-started", "name": "Bash", "input": {}, "promptUuid": "p"},
    _tool("Bash", "t9", command="ccc continue-session start -b -A x -D 30 -f /tmp/h.md"),
    {"type": "last-prompt", "lastPrompt": "go", "leafUuid": "l"},
    _user("Stop hook feedback:\nkeep going", isMeta=True),
    _queue("enqueue", NOTICE),
    _queue("dequeue"),
]
#: One message typed while a tool runs, in the order Claude Code writes it (2.1.358).
REPLY_ROWS: list[dict[str, Any]] = [
    _queue("enqueue", "wait"),
    {**_queue("remove", "wait"), "reason": "absorbed_mid_turn"},
    {
        "type": "attachment",
        "isSidechain": False,
        "attachment": {
            "type": "queued_command",
            "prompt": "wait",
            "commandMode": "prompt",
            "origin": {"kind": "human"},
            "humanTurn": True,
        },
        "renderedRole": "system",
    },
]


# ------------------------------------------------------------------------------- mode


@pytest.mark.parametrize(
    ("content", "env", "starting", "stored"),
    [
        ('{"break_handoff": {"mode": "enforce"}}', {}, "enforce", "enforce"),
        ('{"break_handoff": {"mode": "off"}}', {"CC_RELAY_BREAK": "enforce"}, "off", "off"),
        (
            '{"break_handoff": {"mode": "shadow"}}',
            {"CC_RELAY_BREAK": "enforce"},
            "enforce",
            "shadow",
        ),
        (
            '{"break_handoff": {"mode": "enforce"}}',
            {"CC_RELAY_BREAK": "shadow"},
            "shadow",
            "shadow",
        ),
        ('{"break_handoff": {"mode": "enforce"}}', {"CC_RELAY_BREAK": "0"}, "off", "off"),
        ('{"break_handoff": {"mode": "enforce"}}', {"CC_RELAY_BREAK": "yes"}, "off", "off"),
        ('{"break_handoff": {"mode": "enforce"}}', {"CC_NO_CONTEXT_RELAY": "1"}, "off", "off"),
        ('{"break_handoff": {"mode": "on"}}', {}, "off", "off"),
        ('{"break_handoff": {"mode": ["enforce"]}}', {}, "off", "off"),
        ("{}", {}, "off", "off"),
        ("[1", {}, "off", "off"),
        (None, {"CC_RELAY_BREAK": "enforce"}, "off", "off"),
    ],
)
def test_mode(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str | None,
    env: dict[str, str],
    starting: str,
    stored: str,
) -> None:
    """The file's ``off`` beats the env, an unreadable file is ``off``, and only the start
    lets the env lift ``shadow``."""
    for name in (planned_break.MODE_ENV, planned_break.KILL_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "modes.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert planned_break.mode(str(path), SID, starting=True) == starting
    assert planned_break.mode(str(path), SID) == stored


@pytest.mark.parametrize(
    ("sessions", "on"),
    [
        ([SID], True),
        (["other", SID], True),
        (["other"], False),
        ([SID[:8]], False),
        ([], False),
        (SID, False),
        ([SID, 7], False),
        (None, False),
    ],
)
def test_the_session_list_limits_enforce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions: Any, on: bool
) -> None:
    """A trial is on for the listed sessions only, and no env value lifts the list; a list
    never makes a mode stronger."""
    monkeypatch.delenv(planned_break.KILL_ENV, raising=False)
    path = tmp_path / "modes.json"
    for env in ("", "enforce"):
        monkeypatch.setenv(planned_break.MODE_ENV, env)
        for stored in ("enforce", "shadow", "off"):
            section = {"mode": stored, "sessions": sessions}
            path.write_text(json.dumps({"break_handoff": section}), encoding="utf-8")
            lifted = stored == "enforce" or (env and stored == "shadow")
            now = planned_break.mode(str(path), SID, starting=True)
            assert now == (("enforce" if on else "shadow") if lifted else stored)
            why = planned_break.mode_refusal(str(path), SID, starting=True)
            assert ("not on for this session" in why) is bool(lifted and not on)


# ------------------------------------------------------------------------- transcript


@pytest.mark.parametrize(
    ("after", "why"),
    [
        ([], ""),
        ([_user("typed")], "prompt"),  # no origin = a person
        ([_user("typed", turnOrigin="human")], "prompt"),
        ([_user(NOTICE, turnOrigin="human", origin={"kind": "task-notification"})], "prompt"),
        ([_user(NOTICE, **MACHINE)], ""),
        ([_user("cron", turnOrigin="scheduled")], ""),
        ([_user("x", isSidechain=True), _block("later")], ""),
        ([_delivered("prompt", "human")], "prompt"),
        ([_delivered("prompt", None)], "prompt"),
        ([_delivered("prompt", "peer")], "prompt"),
        ([_delivered("task-notification", None)], ""),
        ([_user("wait", isMeta=True, turnOrigin="peer", origin={"kind": "peer"})], "prompt"),
        ([_user("go on", isMeta=True, turnOrigin="scheduled")], ""),
        ([{"type": "attachment", "attachment": {"type": "new", "humanTurn": True}}], "prompt"),
        ([{"type": "attachment", "attachment": {"type": "new", "prompt": "x"}}], "prompt"),
        ([{"type": "new", "message": {"role": "user", "content": "x"}}], "prompt"),
        (OWN_ROWS, ""),
        ([*OWN_ROWS, *REPLY_ROWS[:1]], "queued"),
        ([*OWN_ROWS, *REPLY_ROWS[2:]], "prompt"),
        ([_queue("enqueue", "hi")], "queued"),
        ([_queue("enqueue", "hi"), _queue("popAll")], "queued"),
        ([_queue("enqueue", NOTICE)], ""),
        ([_tool("Agent")], "agent"),
        ([_tool("SendMessage")], "agent"),
        ([_tool("Bash", command="make"), _launched("t1")], "agent"),
        ([_tool("Bash", command="make")], ""),
        ([_tool("Bash", command=f"tp wake-wait -S {SID}"), _launched("t1")], ""),
        ([_tool("Bash", command="tp wake-wait -S other"), _launched("t1")], "agent"),
    ],
)
def test_what_counts_as_new_after_the_block(after: list[dict[str, Any]], why: str) -> None:
    """Only rows whose own metadata proves a machine wrote them pass."""
    rows = [_user("earlier"), _tool("Agent"), _block(), *after]
    found = planned_break.rows_refusal(rows, SID, ANCHOR)
    assert (why in found) if why else not found


@pytest.mark.parametrize(
    ("queue", "waits"),
    [
        ([_queue("enqueue", "a"), _queue("dequeue")], False),
        ([_queue("enqueue", "a"), _queue("enqueue", NOTICE), _queue("remove", "a")], False),
        ([_queue("enqueue", "a"), _queue("enqueue", "b"), _queue("dequeue")], True),
        ([_queue("enqueue", "a"), _queue("popAll", "a")], False),
        ([_queue("enqueue", "a"), _queue("remove")], False),
        # the enqueue row written after its remove row: only the delivery clears it
        ([_queue("remove", "a"), _queue("enqueue", "a"), _absorbed("a"), *_turn("b")], False),
        ([_queue("remove", "a"), _queue("enqueue", "a"), *_turn("b"), *_turn("c")], True),
        # a cross-session message loses an attribute on its way out of the queue
        ([_queue("enqueue", _peer("a", HOP)), *_gone(_peer("a")), *_turn("b"), *_turn("c")], False),
        ([_queue("enqueue", _peer("a", HOP)), _queue("dequeue"), _from_peer(_peer("a"))], False),
        ([_queue("enqueue", "a"), _from_peer("a")], False),
        # a message overtakes a notification, or another message
        ([_queue("enqueue", NOTICE), *_turn("a"), *_turn("b"), _queue("enqueue", "c")], True),
        ([_queue("enqueue", NOTICE), *_turn("a"), *_turn("b")], False),
        ([_queue("enqueue", "a"), *_turn("b")], True),
        ([_queue("enqueue", "a"), *_turn("b"), _queue("dequeue"), _user("a")], False),
        # one delivery is one message, whichever row comes first
        ([_queue("enqueue", "a"), *_turn("a")], True),
        ([_queue("enqueue", "a"), *_turn("a"), _queue("dequeue"), _user("a")], False),
        ([_queue("enqueue", "a"), _queue("enqueue", "a"), *_gone("a")], True),
        ([_queue("enqueue", "a"), _queue("enqueue", "a"), *reversed(_gone("a"))], True),
        # what is no delivery: a quote, a subagent's prompt, a row before the enqueue row
        ([_queue("enqueue", "a"), _said("a")], True),
        ([_queue("enqueue", "a"), _user("a", isSidechain=True)], True),
        ([_queue("enqueue", "a"), _user("you said: a")], True),
        ([_user("a"), _queue("enqueue", "a")], True),
        ([_queue("enqueue", "a"), _absorbed("a")], False),
    ],
)
def test_a_message_queued_before_the_block_still_counts(
    queue: list[dict[str, Any]], waits: bool
) -> None:
    """One row the replay could not place made every later message look pending for the rest
    of the session; and a pending message must not pass for a delivered one."""
    found = planned_break.rows_refusal([*queue, _block()], SID, ANCHOR)
    assert bool(found) is waits


def test_an_unknown_queue_operation_is_unproven() -> None:
    """A new kind of queue row must refuse, not be skipped."""
    with pytest.raises(planned_break.Unproven):
        planned_break.rows_refusal([_queue("shuffle", "a"), _block()], SID, ANCHOR)


def test_unreadable_transcripts_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed line, a half-written last line, a missing file or a missing block row is
    unknown; a last line completed meanwhile is read."""
    path = tmp_path / "t.jsonl"
    good = json.dumps(_block()) + "\n"
    naps: list[float] = []
    monkeypatch.setattr(planned_break.time, "sleep", naps.append)
    ask = partial(planned_break.transcript_refusal, path, SID, ANCHOR)

    assert "unreadable" in ask()
    path.write_text(good, encoding="utf-8")
    assert ask() == ""
    path.write_text("{bad\n" + good, encoding="utf-8")
    assert "unreadable line" in ask()
    path.write_text(good + '{"type"', encoding="utf-8")
    assert "incomplete" in ask() and len(naps) == planned_break.PARTIAL_READS
    monkeypatch.setattr(
        planned_break.time, "sleep", lambda _s: path.write_text(good, encoding="utf-8")
    )
    assert ask() == ""
    assert "not in the transcript" in planned_break.transcript_refusal(path, SID, "gone")


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (STOP, True),
        (STOP.replace(" -b ", " --planned-break "), True),
        (STOP.replace(" -b ", " "), False),
        (STOP.replace(" -b ", " -bx "), False),
        ("he said: " + STOP, False),
    ],
)
def test_the_anchor_is_the_stop_block_that_asked(text: str, found: bool) -> None:
    rows = [_block("old"), _user("x"), _block("new", text)]
    assert planned_break.find_anchor(rows) == ("new" if found else "old")


@pytest.mark.parametrize(
    ("source", "message", "refused"),
    [
        ("collector", "slow", True),
        ("provider:tp", "held items unreadable", True),
        ("provider:tp", "plan rows missing", True),
        ("todo-list", "no answer", True),
        ("provider:weather", "explained late", False),
    ],
)
def test_warnings_about_held_work_refuse(source: str, message: str, refused: bool) -> None:
    doc = {"facts": [{"kind": "warning", "fields": {"source": source, "message": message}}]}
    assert bool(planned_break.facts_refusal([], doc)) is refused
    assert planned_break.facts_refusal([("tp", "down")], {"facts": []})
    assert planned_break.facts_refusal([], None)


# ------------------------------------------------------------------- the faked session


class _Break:
    """An enforce policy file, a transcript that ends in the Stop block, a scripted box."""

    def __init__(self, harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        self.harness, self.monkeypatch = harness, monkeypatch
        self.policy = harness.tmp / "modes.json"
        self.mode("enforce")
        monkeypatch.setenv(planned_break.POLICY_ENV, str(self.policy))
        for name in (planned_break.MODE_ENV, planned_break.KILL_ENV):
            monkeypatch.delenv(name, raising=False)
        self.transcript = harness.tmp / "clean.jsonl"
        self.add(_user("go", turnOrigin="human"), _block())
        self.box: list[str] = []  # the next answers; then ``empty``
        self.asked: list[str] = []
        monkeypatch.setattr(planned_break, "_draft_check", self._check)
        monkeypatch.setattr(planned_break, "ACCEPT_RETRY_SEC", 0.0)
        self.facts = {"facts": []}  # type: dict[str, Any]
        self.stored_snapshot = continue_session._stored_snapshot
        monkeypatch.setattr(continue_session, "_stored_snapshot", lambda *_a: self.facts)
        self.real_scrub = handoff_doc._scrub
        self.scrub_with("redact")

    def scrub_with(self, mode: str) -> None:
        stub = stub_scrubber(self.harness.tmp, mode)
        self.monkeypatch.setattr(
            handoff_doc,
            "_scrub",
            lambda text, _policy, *rest: self.real_scrub(text, stub.scrub_cmd, *rest),
        )

    def _check(self, session_id: str) -> DraftCheck:
        self.asked.append(session_id)
        return DraftCheck(self.box.pop(0) if self.box else "empty", "scripted")

    def mode(self, name: str, **more: Any) -> None:
        section = {"mode": name, **more}
        self.policy.write_text(json.dumps({"break_handoff": section}), encoding="utf-8")

    def add(self, *rows: dict[str, Any]) -> None:
        with self.transcript.open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def opened(self) -> Any:
        """One ``start -b`` whose successor started and did not accept yet."""
        self.harness.accept_on_sleep = False
        assert self.harness.start("-b", "-w", "0") == continue_session.EXIT_WAITING
        transfer = _only_transfer()
        with Store() as store:
            store.claim_draft(transfer.target_session)
        return _only_transfer()


@pytest.fixture(name="brk")
def _brk(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> _Break:
    return _Break(harness, monkeypatch)


def _active() -> Any:
    with Store() as store:
        return store.active_transfer(SID)


def _ps_unreadable(brk: _Break) -> None:
    brk.monkeypatch.setattr(claude_adapter, "_children_map", PsFailed)


_WARNED = {"facts": [{"kind": "warning", "fields": {"source": "collector", "message": "x"}}]}

#: Everything that makes ``start -b`` refuse, each alone.
REASONS: dict[str, Callable[[_Break], Any]] = {
    "mode": lambda b: b.mode("shadow"),
    "not on for this session": lambda b: b.mode("enforce", sessions=["other"]),
    "prompt": lambda b: b.add(_user("wait", turnOrigin="human")),
    "queued": lambda b: b.add(_queue("enqueue", "wait")),
    "agent": lambda b: b.add(_tool("Agent")),
    "in flight": _ps_unreadable,
    "facts": lambda b: b.facts.update(_WARNED),
    "text": lambda b: b.box.append("text"),
    "typing": lambda b: b.box.append("typing"),
    "unknown": lambda b: b.box.append("unknown"),
}


@pytest.mark.parametrize("reason", REASONS)
def test_each_reason_refuses_and_only_a_planned_break(
    brk: _Break, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    """Nothing opens and no active transfer stays behind; a plain ``start`` in the same
    world asks none of it."""
    REASONS[reason](brk)
    assert brk.harness.start("-b", "-D", "0") == 1
    err = capsys.readouterr().err
    assert continue_session.FIX_THE_FILE not in err  # a new file would not help
    refused = [ln for ln in err.splitlines() if ln.startswith("error: ")]
    assert len(refused) == 1 and reason in refused[0]
    assert not brk.harness.launches and _active() is None

    brk.asked.clear()
    assert brk.harness.start("-D", "0") == 0
    assert len(brk.harness.launches) == 1 and not brk.asked
    assert _transfers()[-1].origin == ""


_PART = "\n".join(f"## {title}\n\ntext\n" for title in handoff_doc.MODEL_SECTIONS)


@pytest.mark.parametrize(
    "bad",
    [
        _PART + "\n## To-do list\n\n- x\n",
        _PART.replace("## First steps", "First steps"),
        _PART.replace("text\n", "\n"),
        _PART + "\x07",
        "x" * (handoff_doc.MODEL_MAX_BYTES + 1) + "\n" + _PART,
        b"\xff" + _PART.encode(),
        None,
    ],
    ids=["fourth heading", "missing", "empty", "control", "too long", "not utf-8", "no file"],
)
def test_a_bad_file_says_so_and_the_same_command_then_works(
    brk: _Break, capsys: pytest.CaptureFixture[str], bad: str | bytes | None
) -> None:
    """A file the session can repair looked like a refusal, so the session gave up."""
    file = brk.harness.file
    if bad is None:
        file.unlink()
    else:
        file.write_bytes(bad.encode() if isinstance(bad, str) else bad)
    assert brk.harness.start("-b") == 1
    assert capsys.readouterr().err.splitlines()[-1] == continue_session.FIX_THE_FILE
    assert not brk.harness.launches and _active() is None
    file.write_text(_PART, encoding="utf-8")
    assert brk.harness.start("-b") == 0


def test_no_block_no_handoff(brk: _Break) -> None:
    """``start -b`` typed without a Stop block that asked for it has no anchor."""
    brk.transcript.write_text(json.dumps(_user("go")) + "\n", encoding="utf-8")
    assert brk.harness.start("-b") == 1
    assert not brk.harness.launches and not brk.asked


def test_a_planned_break_hands_off_and_stores_what_later_checks_read(brk: _Break) -> None:
    """With the facts ``start`` really froze: without a ``collect`` before it they carry the
    missing-capture warning, which once refused every planned break."""
    brk.monkeypatch.setattr(continue_session, "_stored_snapshot", brk.stored_snapshot)
    assert brk.harness.start("-b") == 0
    done = _only_transfer()
    frozen = brk.stored_snapshot(SID, done.facts_snapshot)
    assert frozen is not None and handoff_facts.NO_CAPTURE in frozen["warnings"]
    assert (done.origin, done.break_policy, done.break_anchor) == (
        "break",
        str(brk.policy),
        ANCHOR,
    )
    assert len(brk.asked) == 2  # when it begins and at the launcher call


def test_a_draft_at_the_launcher_call_opens_nothing(brk: _Break) -> None:
    """The second check catches what was typed while the facts and sidecars were written."""
    brk.box += ["empty", "text"]
    assert brk.harness.start("-b") == 1
    failed = _only_transfer()
    assert not brk.harness.launches and failed.state == "failed" and _active() is None
    with Store() as store:
        row = store.get(failed.target_session)
        assert row is not None and row.archived  # its draft can no longer be launched
    assert brk.harness.start("-b") == 0  # nothing had started: the same block may ask again


@pytest.mark.parametrize(
    ("value", "found"),
    [
        (None, {}),
        ("", {}),
        ("accept", {"accept": 30.0}),
        ("launch:5, close:600", {"launch": 5.0, "close": 60.0}),
        ("start:5,accept:0,launch:-3,close:nan", {}),
        ("accept:soon", {}),
    ],
)
def test_the_test_pause_is_off_by_default_and_bounded(
    monkeypatch: pytest.MonkeyPatch, value: str | None, found: dict[str, float]
) -> None:
    monkeypatch.delenv(planned_break.PAUSE_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(planned_break.PAUSE_ENV, value)
    assert planned_break.read_pauses() == found


def _record_pauses(brk: _Break, during: Callable[[str], None] = lambda _p: None) -> list[str]:
    """Replace the wait itself: the points in order, *during* runs while one holds."""
    seen: list[str] = []

    def _hold(_sid: str, _tid: str, point: str, _seconds: float, beat: Any = None) -> None:
        beat()
        seen.append(point)
        during(point)

    brk.monkeypatch.setattr(planned_break, "hold", _hold)
    return seen


@pytest.mark.parametrize(("flags", "value"), [(("-b",), ""), (("-D", "0"), "launch,accept,close")])
def test_only_a_planned_break_pauses_and_only_with_the_variable(
    brk: _Break, flags: tuple[str, ...], value: str
) -> None:
    """A pause outside a test would delay every handoff; a plain ``start`` ignores it."""
    brk.monkeypatch.setenv(planned_break.PAUSE_ENV, value)
    seen = _record_pauses(brk)
    assert brk.harness.start(*flags) == 0
    assert not seen and not planned_break.take_close_pause(_only_transfer())


def test_the_pauses_sit_between_the_checks(brk: _Break) -> None:
    """``launch`` comes before the last check of the start, ``accept`` after it; the closer
    gets its seconds once."""
    asked: list[int] = []
    brk.monkeypatch.setenv(planned_break.PAUSE_ENV, "launch,accept,close:7")
    seen = _record_pauses(brk, lambda _p: asked.append(len(brk.asked)))
    assert brk.harness.start("-b") == 0
    assert seen == ["launch", "accept"] and asked == [1, 2]
    done = _only_transfer()
    assert [planned_break.take_close_pause(done) for _ in range(2)] == [7.0, 0.0]


@pytest.mark.parametrize("change", [{"name": "off"}, {"name": "enforce", "sessions": []}])
def test_the_mode_switched_off_in_the_launch_pause_opens_nothing(
    brk: _Break, change: dict[str, Any]
) -> None:
    brk.monkeypatch.setenv(planned_break.PAUSE_ENV, "launch")
    _record_pauses(brk, lambda _p: brk.mode(**change))
    assert brk.harness.start("-b") == 1
    assert not brk.harness.launches and _only_transfer().state == "failed"


def test_a_pause_is_logged_and_ends(brk: _Break) -> None:
    """The log line is how a test sees the pause, and how a forgotten variable is found."""
    naps: list[float] = []
    beats: list[int] = []
    brk.monkeypatch.setattr(planned_break.time, "sleep", naps.append)
    planned_break.hold(SID, "t1", "accept", 1000, lambda: beats.append(1))
    assert sum(naps) == planned_break.PAUSE_MAX_SEC and len(beats) == len(naps)
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert log.count("\tbreak-pause\ttransfer t1") == 2


@pytest.mark.parametrize("flag", ["-L", "-C", "-T", "-X"])
def test_flags_that_do_not_combine(brk: _Break, flag: str) -> None:
    assert brk.harness.start("-b", flag) == 2
    assert not _transfers()


def test_origins_never_mix(brk: _Break, capsys: pytest.CaptureFixture[str]) -> None:
    """Each kind of start leaves the other's active transfer exactly as it is, also with
    the mode ``off``."""
    first = brk.opened()
    for mode in ("enforce", "off"):
        brk.mode(mode)
        assert brk.harness.start("-w", "0") == 1
        assert "planned break" in capsys.readouterr().err
        assert _only_transfer() == first
    brk.mode("enforce")
    assert cli.main(["continue-session", "abort", first.transfer_id]) == 0
    assert brk.harness.start("-w", "0") == continue_session.EXIT_WAITING
    plain = _active()
    launches = list(brk.harness.launches)
    for mode in ("enforce", "off"):
        brk.mode(mode)
        assert brk.harness.start("-b", "-w", "0") == 1
        assert "leaves it alone" in capsys.readouterr().err
        assert _active() == plain and brk.harness.launches == launches


def test_a_repeated_start_keeps_its_transfer_and_anchor(brk: _Break) -> None:
    """A second Stop block must not hide a reply that came between the two blocks."""
    first = brk.opened()
    brk.add(_block("anchor-2"))
    assert brk.harness.start("-b", "-w", "0") == continue_session.EXIT_WAITING
    again = _only_transfer()
    assert (again.transfer_id, again.origin, again.break_anchor) == (
        first.transfer_id,
        "break",
        ANCHOR,
    )
    brk.add(_user("wait", turnOrigin="human"), _block("anchor-3"))
    assert brk.harness.start("-b", "-w", "0") == 1
    assert _only_transfer().state == "failed" and len(brk.harness.launches) == 1


def test_one_stop_block_starts_one_successor(brk: _Break) -> None:
    """After a started successor was given up only a later break may ask again."""
    first = brk.opened()
    assert cli.main(["continue-session", "abort", first.transfer_id]) == 0
    assert brk.harness.start("-b", "-w", "0") == 1
    assert len(brk.harness.launches) == 1
    brk.add(_block("anchor-2"))
    assert brk.harness.start("-b", "-w", "0") == continue_session.EXIT_WAITING


# -------------------------------------------------------------------------- last reply


def _says(text: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _first_prompt() -> str:
    with Store() as store:
        row = store.get(_transfers()[-1].target_session)
        assert row is not None
        return str(row.prompt)


@pytest.mark.parametrize("facts_only", [False, True])
def test_the_successor_shows_the_unread_reply_first(brk: _Break, facts_only: bool) -> None:
    """The person never saw the reply that ended the turn: the handoff held only what the
    model chose to copy. The whole text stays in the record; a long one is cut and says so."""
    report = "REPORT\n## To-do list\n" + "x" * 10_000
    brk.transcript.write_text("", encoding="utf-8")
    brk.add(_user("go", turnOrigin="human"), _says(report), _block("first"), _says("TRY FAILED"))
    brk.add(_block(), _says("HANDING OFF"))
    if facts_only:
        code = cli.main(["continue-session", "start", "-A", "private", "-b", "-F"])
    else:
        code = brk.harness.start("-b")
    assert code == 0
    prompt = _first_prompt()
    first, last = prompt.index("`Last reply of the old session:`"), prompt.index("relaunch every")
    assert prompt.index("continue-session accept") < first < last
    assert "\n    REPORT\n    ## To-do list\n    xxx" in prompt
    assert f"ccc continue-session facts {SID} -k last_reply)" in prompt
    entry = prompt[prompt.index(last_reply.HEAD) : prompt.index("## First steps")]
    assert 3900 < entry.count("x") < 4100 and "HANDING OFF" not in entry
    frozen = brk.stored_snapshot(SID, _only_transfer().facts_snapshot)
    assert frozen is not None
    (fact,) = [f for f in frozen["facts"] if f["kind"] == "last_reply"]
    assert fact["fields"]["text"] == f"{report}\n\nTRY FAILED"


def test_a_turn_without_text_says_so_and_stops_nothing(brk: _Break) -> None:
    assert brk.harness.start("-b") == 0
    assert "- last reply of the old session: none (" in _first_prompt()


def test_a_plain_start_has_no_last_reply(brk: _Break) -> None:
    brk.add(_says("REPORT"), _block())
    assert brk.harness.start() == 0
    assert "last reply" not in _first_prompt().lower()


# ------------------------------------------------------------------------ open sources


def test_the_list_of_open_sources_names_a_close_that_was_given_up(
    brk: _Break, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dropped close leaves no token: without the list nobody would find the open tab."""

    def _listed() -> list[dict[str, str]]:
        capsys.readouterr()
        assert cli.main(["continue-session", "status", "-o", "-j"]) == 0
        found = json.loads(capsys.readouterr().out)
        assert isinstance(found, list)
        return found

    brk.monkeypatch.setattr(
        terminal, "ps_table", lambda: {4242: PsRow(1, "ttys007", "S", "claude")}
    )
    assert not _listed()
    assert brk.harness.start("-b") == 0
    done = _only_transfer()
    (row,) = _listed()
    assert (row["session"], row["successor"]) == (SID, done.target_session)
    assert (row["tty"], row["close"]) == ("/dev/ttys007", "close pending")
    with Store() as store:
        source = store.get(SID)
        assert source is not None and store.retire_close(SID, source.close_token)
    assert [row["close"] for row in _listed()] == ["close by hand"]
    assert cli.main(["continue-session", "status", "-o"]) == 0
    assert "close by hand" in capsys.readouterr().out
    brk.monkeypatch.setattr(type(brk.harness.adapter), "discover", lambda _self: [])
    assert not _listed()


# ------------------------------------------------------------------------------ accept


def _accept(brk: _Break, transfer: Any) -> tuple[int, bool]:
    """``accept`` in the successor: ``(exit code, did the ownership hook run?)``."""
    log = brk.harness.tmp / "hook.log"
    _hooks(brk.monkeypatch, [_ok_hook(brk.harness.tmp, log)])
    _as_successor(brk.monkeypatch, brk.harness, transfer.transfer_id)
    code = cli.main(["continue-session", "accept", transfer.transfer_id])
    return code, log.exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.box.append("text"),
        lambda b: b.box.append("typing"),
        lambda b: b.box.extend(["unknown"] * 4),
        lambda b: b.mode("off"),
        lambda b: b.mode("enforce", sessions=["the-successor"]),
        lambda b: b.add(_queue("enqueue", "wait")),
        lambda b: b.add(_user("wait", turnOrigin="human")),
        lambda b: b.add(_tool("Agent")),
        lambda b: b.transcript.unlink(),
    ],
    ids=["text", "typing", "unknown", "mode", "list", "queued", "prompt", "agent", "unreadable"],
)
def test_a_change_before_the_accept_keeps_the_source(
    brk: _Break, change: Callable[[_Break], Any]
) -> None:
    """The person came back between open and accept: no hook runs, the source stays current,
    and the stamped refusal lets the sweep close the orphan successor."""
    transfer = brk.opened()
    change(brk)
    assert _accept(brk, transfer) == (1, False)
    failed = _only_transfer()
    assert failed.state == "failed" and failed.accept_refused_at > 0 and not failed.hooks_at
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to


def _reply(prompt: str = "wait") -> bool:
    """The source's prompt hook, which runs before the message is in the transcript: was the
    prompt blocked with the pointer to the successor?"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert hooks.handle_user_prompt({"session_id": SID, "cwd": "/repo", "prompt": prompt}) == 0
    return "handed off to session" in out.getvalue()


@pytest.mark.parametrize("during", [False, True], ids=["before", "during"])
def test_a_reply_the_transcript_does_not_show_yet_refuses_the_accept(
    brk: _Break, during: bool
) -> None:
    """The accept took over 37 ms before a message sent earlier was written: the source's
    prompt hook must refuse it, before the accept's checks and after the last of them."""
    transfer = brk.opened()
    if during:
        checks = planned_break.accept_refusal

        def _checked(*args: Any) -> str:
            why = checks(*args)
            _reply()
            return why

        brk.monkeypatch.setattr(planned_break, "accept_refusal", _checked)
    else:
        _reply()
    assert _accept(brk, transfer) == (1, False)
    failed = _only_transfer()
    assert failed.state == "failed" and failed.accept_refused_at > 0 and not failed.hooks_at
    assert "accept refused: a prompt came in" in failed.failure
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to


def test_a_prompt_that_ends_no_handoff(brk: _Break) -> None:
    """A task notification is nobody's reply, and a begun ownership move is never undone."""
    transfer = brk.opened()
    _reply(NOTICE)
    assert _only_transfer().state == "opened"
    with Store() as store:
        assert store.begin_accept_hooks(transfer.transfer_id, 5)
    _reply()
    assert _only_transfer().state == "opened"


def test_an_unchanged_accept_takes_over(brk: _Break) -> None:
    """``unknown`` is asked again; once the hooks may run, a repeated start aborts nothing.
    The session list names only the source, never its successor."""
    brk.mode("enforce", sessions=[SID])
    transfer = brk.opened()
    brk.box += ["unknown", "unknown", "unknown"]
    assert _accept(brk, transfer) == (0, True)
    done = _only_transfer()
    assert done.state in ("accepted", "finalized") and done.hooks_at > 0


def _while_hooks_run(brk: _Break, action: Callable[[], Any]) -> None:
    """Run *action* after the accept's last check, before anything is accepted."""
    publish = continue_session._publish_steps

    def _publish(*args: Any) -> Any:
        action()
        return publish(*args)

    brk.monkeypatch.setattr(continue_session, "_publish_steps", _publish)


@pytest.mark.parametrize("planned", [True, False], ids=["break", "ordinary"])
def test_replies_while_ownership_moves_reach_the_successor(
    brk: _Break, capsys: pytest.CaptureFixture[str], planned: bool
) -> None:
    """Nothing told the successor about a message typed after the accept's last check, and
    the old tab was closed. A repeated accept tells it again."""
    if planned:
        transfer = brk.opened()
    else:
        brk.harness.accept_on_sleep = False
        assert brk.harness.start("-w", "0") == continue_session.EXIT_WAITING
        transfer = _only_transfer()
    blocked: list[bool] = []
    texts = [f"first {DUMMY_VALUE}\n## not a header", NOTICE, "<agent-message from='x'>hi", "last"]
    _while_hooks_run(brk, lambda: blocked.extend(_reply(text) for text in texts))
    capsys.readouterr()
    assert _accept(brk, transfer) == (0, True)
    out = capsys.readouterr().out
    assert blocked == [False] * 4  # the old session gets them too: the accept may still fail
    assert DUMMY_VALUE not in out and NOTICE not in out
    marks = [f"> first {PLACEHOLDER}", "> ## not a header", "another session", "> last"]
    assert [out.index(mark) for mark in marks] == sorted(out.index(mark) for mark in marks)
    stored = json.loads(_only_transfer().late_messages)
    assert len(stored) == 3 and "last" not in _only_transfer().late_messages
    assert all(stat.S_IMODE(Path(item["file"]).stat().st_mode) == 0o600 for item in stored)

    assert cli.main(["continue-session", "accept", "-j", transfer.transfer_id]) == 0
    again = json.loads(capsys.readouterr().out)["late_messages"]
    assert [item["from"] for item in again] == ["tab", "session", "tab"]
    assert again[-1]["text"].strip() == "last"
    assert _reply("too late")  # finalized: blocked with the pointer, and not recorded
    assert len(json.loads(_only_transfer().late_messages)) == 3


@pytest.mark.parametrize("size", [10, late_messages.CONTEXT_MAX_CHARS])
def test_the_automatic_accept_passes_replies_on(brk: _Break, size: int) -> None:
    """Its note is cut to 200 bytes; a text too long for a hook's context is named instead."""
    transfer = brk.opened()
    _hooks(brk.monkeypatch, [_ok_hook(brk.harness.tmp, brk.harness.tmp / "hook.log")])
    _as_successor(brk.monkeypatch, brk.harness, transfer.transfer_id)
    _while_hooks_run(brk, lambda: _reply("w" * size))
    with Store() as store:
        note = continue_session.auto_accept(
            store, transfer.target_session, [transfer], 0, config.load_config()
        )
    assert note.startswith(continue_session.AUTO_ACCEPT_NOTE.format(transfer=transfer.transfer_id))
    assert ("> " + "w" * size in note) is (size == 10)
    assert (f"accept {transfer.transfer_id}" in note) is (size != 10)
    assert len(note) < late_messages.CONTEXT_MAX_CHARS + 1000


def test_a_reply_that_loses_to_the_finalize_is_blocked(brk: _Break) -> None:
    """The scrub takes seconds: ownership can move meanwhile, and the accept has read the
    messages by then. The prompt must not pass unrecorded."""
    transfer = brk.opened()
    with Store() as store:
        assert store.begin_accept_hooks(transfer.transfer_id, 5)
    original = handoff_doc.scrub_text

    def _slow(*args: Any, **kwargs: Any) -> tuple[str, str]:
        with Store() as store:
            store.set_handoff_lineage(SID, transfer.target_session, 6)
        return original(*args, **kwargs)

    brk.monkeypatch.setattr(handoff_doc, "scrub_text", _slow)
    assert _reply()
    assert not _only_transfer().late_messages
    assert not list(Path(transfer.handoff_path).parent.glob("*.late-*"))


def test_a_reply_the_scrubber_withholds_is_still_announced(
    brk: _Break, capsys: pytest.CaptureFixture[str]
) -> None:
    transfer = brk.opened()
    brk.scrub_with("exit3")
    _while_hooks_run(brk, lambda: _reply("secret words"))
    assert _accept(brk, transfer) == (0, True)
    out = capsys.readouterr().out
    assert late_messages.WITHHELD in out and "secret words" not in out


def test_text_ccc_typed_is_not_the_users(brk: _Break) -> None:
    """The prompt hook cannot tell a typed prompt from one ccc pasted; the ledger can."""
    transfer = brk.opened()
    with Store() as store:
        assert store.begin_accept_hooks(transfer.transfer_id, 5)
    input_ledger.record(
        Store,
        session_id=SID,
        kind="await_paste",
        origin="automation",
        text="a wake",
        config_dir="",
        cwd="/repo",
        transcript=brk.transcript,
        paste=True,
    )
    _reply("a wake")
    _reply("mine")
    with Store() as store:
        found = late_messages.collect(store, transfer.transfer_id)
    assert [item["from"] for item in found] == ["ccc", "tab"]
    shown = late_messages.render(found)
    assert shown.count(late_messages.SENDERS["tab"]) == 1 and late_messages.SENDERS["ccc"] in shown


def test_a_refused_start_never_aborts_a_transfer_whose_hooks_began(brk: _Break) -> None:
    transfer = brk.opened()
    with Store() as store:
        assert store.begin_accept_hooks(transfer.transfer_id, 5)
    brk.box.append("text")
    assert brk.harness.start("-b", "-w", "0") == continue_session.EXIT_WAITING
    assert _only_transfer().state == "opened" and brk.box == ["text"]


def test_a_slow_check_refuses(brk: _Break) -> None:
    """The prompt hook has 60 s in all: a check over its share must not start the hooks."""
    transfer = brk.opened()
    clock = iter([0.0, 13.0, 13.0, 13.0])
    brk.monkeypatch.setattr(planned_break.time, "monotonic", lambda: next(clock))
    assert "too long" in planned_break.accept_refusal(transfer, brk.transcript)


# ------------------------------------------------------------------------- replacement


def _never(world: _World) -> None:
    del world


def _exits(world: _World) -> None:
    """The successor registers, is seen alive once, then leaves the registry."""
    if world.target in world.registered:
        world.registered.clear()
    elif world.target not in world.transcripts:
        world.start_up(prompted=True)


def _hangs(prompted: bool) -> Callable[[_World], None]:
    def script(world: _World) -> None:
        if world.target not in world.registered:
            world.start_up(prompted=prompted)

    return script


def _claims_only(world: _World) -> None:
    active = world.active()
    if active is not None and not active.target_launched_at:
        world.claim()


def _hooks_then_exits(world: _World) -> None:
    _exits(world)
    active = world.active()
    if active is not None and not active.hooks_at:
        with Store() as store:
            store.begin_accept_hooks(active.transfer_id, world.now())


@pytest.mark.parametrize(
    ("script", "process_there", "launches"),
    [
        (_never, False, 2),  # its draft was withdrawn; the replacement dies too: no third
        (_exits, False, 2),
        (_exits, True, 1),  # missed registry polls are no proof
        (_hooks_then_exits, False, 1),
        (_claims_only, False, 1),  # never-registered
        (_hangs(True), True, 1),  # no-accept
        (_hangs(False), True, 1),  # no-first-turn
    ],
    ids=["never-started", "exited", "still-there", "hooked", "unregistered", "stuck", "no-turn"],
)
def test_one_replacement_and_only_on_proof(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    brk: _Break,
    world: _World,
    capsys: pytest.CaptureFixture[str],
    script: Callable[[_World], None],
    process_there: bool,
    launches: int,
) -> None:
    """Two live successors of one session would both work: only a withdrawn draft or a
    recorded process gone from ``ps`` allows a second one."""
    table = {pid: PsRow(1, "", "S", "claude") for pid in (5000, 5001) if process_there}
    brk.monkeypatch.setattr(terminal, "pid_start", lambda _pid: "Mon Nov  2 20:00:00 2026")
    brk.monkeypatch.setattr(terminal, "ps_table", lambda: {1: PsRow(0, "", "S", "init"), **table})
    world.script = script
    assert brk.harness.start("-b", "-w", "2000") == 1
    assert "nothing moved" in capsys.readouterr().err
    assert len(brk.harness.launches) == launches and _active() is None
    rows = _transfers()
    assert len(rows) == launches and all(row.origin == "break" for row in rows)
    if launches == 2:
        assert [row.break_replaces for row in rows] == ["", rows[0].transfer_id]


def test_a_replacement_needs_a_fresh_admission(brk: _Break, world: _World) -> None:
    """The person started typing while the first successor failed to start."""
    world.script = _never
    brk.box += ["empty", "empty", "text"]
    assert brk.harness.start("-b", "-w", "2000") == 1
    assert len(brk.harness.launches) == 1 and _active() is None
