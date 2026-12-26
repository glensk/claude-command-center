#!/usr/bin/env python3
"""The guards of a planned-break handoff (``continue-session start -b``, tp#3656).

A Stop hook may ask a main session to hand its work to a successor at a planned break. The
person can come back at any moment, so the same questions are asked at three points: by
``start -b`` (before it touches a transfer and again at the launcher call), by the successor's
``accept`` (before the first ownership hook) and by the closer (before the signal):

* **mode** — ``break_handoff.mode`` of the relay policy file (:func:`policy_path`). Only
  ``enforce`` goes on; an unreadable file, a missing key or an unknown value is ``off``.
  ``break_handoff.sessions`` limits it to the SOURCE sessions it lists (:func:`mode`);
* **transcript** — nothing new since the Stop block that asked (:func:`transcript_refusal`):
  no prompt, no queued message, no agent or background task;
* **input box** — provably empty (:func:`bridge_target.draft_check`).

A message is in the transcript only after the prompt hooks ran, so between two reads the
source's own prompt hook answers: its prompt fails the transfer
(:func:`continue_session.source_got_prompt`) unless the ownership hooks have begun. From
then on the prompt is passed on to the successor (:mod:`late_messages`).

Everything that is not proven refuses. A reason never quotes the transcript or the input box.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .bridge_target import DraftCheck

OFF, SHADOW, ENFORCE = "off", "shadow", "enforce"
_RANK = {OFF: 0, SHADOW: 1, ENFORCE: 2}

POLICY_ENV = "CC_RELAY_MODES_FILE"  # the policy file (default: the relay hooks' own)
MODE_ENV = "CC_RELAY_BREAK"  # 0 | off | shadow | enforce
KILL_ENV = "CC_NO_CONTEXT_RELAY"  # 1 = no context relay at all
PAUSE_ENV = "CCC_BREAK_PAUSE"  # tests only: ``<point>[:<seconds>]``, comma-separated

PAUSE_LAUNCH, PAUSE_ACCEPT, PAUSE_CLOSE = "launch", "accept", "close"
PAUSE_POINTS = (PAUSE_LAUNCH, PAUSE_ACCEPT, PAUSE_CLOSE)
PAUSE_DEFAULT_SEC = 30.0
PAUSE_MAX_SEC = 60.0
PAUSE_STEP_SEC = 2.0
PAUSE_SUFFIX = ".break-pause"  # the closer's pause, beside the handoff file

SCAN_BYTES = 32 * 1024 * 1024  # how much of the transcript's end is read
PARTIAL_READS = 3  # a half-written last line is read again this often
PARTIAL_WAIT_SEC = 0.1

ACCEPT_READS = 4  # one draft read, and up to 3 more while it answers ``unknown``
ACCEPT_READ_UNTIL_SEC = 8.0  # no new read after this
ACCEPT_LIMIT_SEC = 12.0  # the accept hook has 60 s and the ownership hooks need 45 s
ACCEPT_RETRY_SEC = 0.5

STOP_HEAD = "Stop hook feedback"
_START_RE = re.compile(r"continue-session start\b[^\n]*?\s(?:-b|--planned-break)(?![\w-])")
_NOTICE_HEAD = "<task-notification>"
_ABSORBED = "queued_command"  # the attachment type of a queued message absorbed mid-turn
#: What Claude Code writes before a message from another session when it delivers it.
_PEER_HEAD = "Another Claude session sent a message:\n"
_PEER_OPEN, _PEER_CLOSE = "<cross-session-message", "</cross-session-message>"
_HOP_CHAIN_RE = re.compile(r'\A(<cross-session-message\b[^>]*?) hop-chain="[^"]*"')
#: Origins Claude Code writes on a turn nobody typed (``turnOrigin`` / ``origin.kind``).
_MACHINE_ORIGINS = frozenset({"task_notification", "task-notification", "scheduled"})
#: Origins on ``isMeta`` rows that Claude Code itself adds; any other named one is a sender.
_OWN_ORIGINS = _MACHINE_ORIGINS | {"system", "auto_continuation", "auto-continuation"}
#: Row types that repeat a prompt's text or carry a ``prompt`` key and are never the prompt.
_ECHO_ROWS = frozenset({"api-request-blob", "system"})
PROMPT_CAME = "a prompt came in after the Stop block"
_WORK_TOOLS = frozenset({"Agent", "Task", "Workflow", "Monitor", "SendMessage"})
#: Facts whose warning makes a handoff incomplete: held items, plans, the to-do list.
_FACT_RE = re.compile(r"\b(?:held|holdings?|plans?|to-?dos?|todo[-_ ]?list)\b", re.IGNORECASE)


class Unproven(Exception):
    """A question that could not be answered; the message is the reason (never content)."""


# ------------------------------------------------------------------------------- mode


def policy_path() -> str:
    """The absolute policy file ``start -b`` reads and stores on the transfer."""
    raw = os.environ.get(POLICY_ENV, "").strip()
    path = Path(raw).expanduser() if raw else Path.home() / ".claude/hooks/cc_relay_modes.json"
    return str(path.absolute())


def _read_policy(path: str, session_id: str) -> tuple[str, bool]:
    """``(mode, is it on for this session?)`` of the policy file."""
    try:
        section = json.loads(Path(path).read_text(encoding="utf-8"))["break_handoff"]
        value = section["mode"]
    except (OSError, ValueError, KeyError, TypeError):
        return OFF, False
    listed = True
    if "sessions" in section:
        ids = section["sessions"]
        listed = (
            isinstance(ids, list) and all(isinstance(i, str) for i in ids) and session_id in ids
        )
    return (value if isinstance(value, str) and value in _RANK else OFF), listed


def _decide(path: str, session_id: str, starting: bool) -> tuple[str, bool]:
    """``(the mode without the session list, is it on for this session?)``."""
    found, listed = _read_policy(path, session_id) if path else (OFF, False)
    if found == OFF or os.environ.get(KILL_ENV, "").strip() == "1":
        return OFF, listed
    env = os.environ.get(MODE_ENV, "").strip().lower()
    if not env:
        return found, listed
    if env not in _RANK:  # "0" and every unknown value
        return OFF, listed
    if starting and env == ENFORCE:
        return ENFORCE, listed
    return min(found, env, key=lambda name: _RANK[name]), listed


def mode(path: str, session_id: str, *, starting: bool = False) -> str:
    """``off`` | ``shadow`` | ``enforce`` now for the SOURCE session *session_id*. The file's
    ``off`` beats every env value.

    The env only lowers the file's mode; at the start (*starting*) ``CC_RELAY_BREAK=enforce``
    also lifts a ``shadow`` file. The accept and the closer never lift: neither the
    successor's tab nor the daemon has the source's env, so the stored file must agree.

    The file's optional ``sessions`` list names the full ids ``enforce`` is on for; any other
    session gets ``shadow`` at most, whatever the env says. Without the key every session is
    on; an empty list, or a value that is no list of strings, is on for nobody.
    """
    found, listed = _decide(path, session_id, starting)
    return SHADOW if found == ENFORCE and not listed else found


def mode_refusal(path: str, session_id: str, *, starting: bool = False) -> str:
    """Why the policy forbids the planned-break handoff of the source *session_id* now
    ("" = ``enforce``)."""
    found, listed = _decide(path, session_id, starting)
    if found != ENFORCE:
        return f"the break handoff mode is {found}"
    return "" if listed else "the break handoff is not on for this session"


# ------------------------------------------------------------------------- transcript


def _read_rows(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """``(rows, partial last line)`` of the transcript's last :data:`SCAN_BYTES`."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - SCAN_BYTES)
        handle.seek(start)
        lines = handle.read().split(b"\n")
    if start:
        lines = lines[1:]  # it may begin mid-line
    rows: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            if index == len(lines) - 1:
                return rows, True
            raise Unproven("the transcript has an unreadable line") from exc
        if not isinstance(row, dict):
            raise Unproven("the transcript has an unreadable line")
        rows.append(row)
    return rows, False


def read_rows(path: Path | None) -> list[dict[str, Any]]:
    """The transcript's rows, or :class:`Unproven`; a half-written last line is awaited."""
    if path is None:
        raise Unproven("the source transcript was not found")
    for attempt in range(PARTIAL_READS + 1):
        if attempt:
            time.sleep(PARTIAL_WAIT_SEC)
        try:
            rows, partial = _read_rows(path)
        except OSError as exc:
            raise Unproven("the source transcript is unreadable") from exc
        if not partial:
            return rows
    raise Unproven("the transcript's last line stayed incomplete")


def _blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def row_text(row: dict[str, Any]) -> str:
    """The text of a transcript row's message (tool calls and thinking left out)."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    return "\n".join(str(b.get("text") or "") for b in _blocks(row) if b.get("type") == "text")


def find_anchor(rows: list[dict[str, Any]]) -> str:
    """The uuid of the last Stop block that asked for ``start -b``, or :class:`Unproven`."""
    for row in reversed(rows):
        if row.get("type") != "user" or not row.get("isMeta") or row.get("isSidechain"):
            continue
        text = row_text(row).lstrip()
        if text.startswith(STOP_HEAD) and _START_RE.search(text):
            uid = row.get("uuid")
            if isinstance(uid, str) and uid:
                return uid
            break
    raise Unproven("no Stop block of this session asked for a planned-break handoff")


def _machine(row: dict[str, Any], origin: object, command_mode: object = None) -> bool:
    """Does the row's own metadata prove that nobody typed it? Contradicting or missing
    metadata counts as typed."""
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    named = [value for value in (row.get("turnOrigin"), kind) if value is not None]
    if command_mode == "task-notification":
        named.append(command_mode)
    return bool(named) and all(
        isinstance(value, str) and value in _MACHINE_ORIGINS for value in named
    )


def is_notice(content: object) -> bool:
    """Is *content* a task notification, which Claude Code submits like a prompt?"""
    return isinstance(content, str) and content.lstrip().startswith(_NOTICE_HEAD)


def _has_sender(holder: dict[str, Any]) -> bool:
    """Does *holder* (a row or its attachment) carry a mark that somebody sent it?"""
    origin = holder.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    named = [value for value in (holder.get("turnOrigin"), kind) if value is not None]
    return (
        bool(holder.get("humanTurn"))
        or "commandMode" in holder
        or any(not isinstance(value, str) or value not in _OWN_ORIGINS for value in named)
    )


def _maybe_prompt(row: dict[str, Any], attachment: dict[str, Any]) -> bool:
    """Could a row that is no known prompt shape still be a message to the session?"""
    if _has_sender(row) or _has_sender(attachment):
        return True
    if row.get("type") in _ECHO_ROWS or row.get("type") == "user":
        return False
    message = row.get("message")
    role = message.get("role") if isinstance(message, dict) else None
    return role == "user" or "prompt" in row or "prompt" in attachment


def _typed(row: dict[str, Any]) -> bool:
    """A prompt row or a delivered queued message that is not proven machine-made; a row of
    another shape counts when it could be one (:func:`_maybe_prompt`)."""
    if row.get("isSidechain"):
        return False
    attachment = row.get("attachment")
    attachment = attachment if isinstance(attachment, dict) else {}
    if row.get("type") == "attachment" and attachment.get("type") == _ABSORBED:
        return not _machine(row, attachment.get("origin"), attachment.get("commandMode"))
    if row.get("type") != "user" or row.get("isMeta"):
        return _maybe_prompt(row, attachment)
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if (
        isinstance(content, list)
        and content
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    ):
        return False
    return not _machine(row, row.get("origin"))


def _queue_key(content: object) -> str | None:
    """A queued or delivered text in the form both sides share (None = no text). Claude Code
    drops the ``hop-chain`` attribute of a cross-session message when it leaves the queue."""
    if isinstance(content, list):
        content = "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    if not isinstance(content, str) or not content.strip():
        return None
    return _HOP_CHAIN_RE.sub(r"\1", content.strip(), count=1)


def _delivered_key(row: dict[str, Any]) -> str | None:
    """The text *row* delivers to the session: a prompt or an absorbed queued message."""
    if row.get("isSidechain"):
        return None
    if row.get("type") == "user":
        text, origin = row_text(row), row.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "peer":
            text = text.removeprefix(_PEER_HEAD)
            if text.startswith(_PEER_OPEN) and _PEER_CLOSE in text:  # advice follows the message
                text = text[: text.rindex(_PEER_CLOSE)] + _PEER_CLOSE
        return _queue_key(text)
    attachment = row.get("attachment")
    if row.get("type") != "attachment" or not isinstance(attachment, dict):
        return None
    return _queue_key(attachment.get("prompt")) if attachment.get("type") == _ABSORBED else None


@dataclass
class _Queue:
    """The prompt queue, replayed. A ``dequeue`` row does not say which message it took, and
    it is not always the first one (a message overtakes task notifications). So it stays an
    open take until the delivered text names the message."""

    held: list[tuple[int, str | None]] = field(default_factory=list)  # (row number, text)
    takes: list[int] = field(default_factory=list)  # row numbers of the open takes
    removed: list[str] = field(default_factory=list)  # left by ``remove``, delivery to come
    early: list[str] = field(default_factory=list)  # delivered, the ``remove`` row to come

    def _drop(self, key: str | None) -> int | None:
        """Forget the oldest held message *key*; its row number, None when there is none."""
        found = next((entry for entry in self.held if key is not None and entry[1] == key), None)
        if found is None:
            return None
        self.held.remove(found)
        return found[0]

    def operate(self, number: int, operation: object, content: object) -> None:
        """Apply the ``queue-operation`` row *number*."""
        key = _queue_key(content)
        if operation == "enqueue":
            self.held.append((number, key))
        elif operation == "popAll":
            self.held.clear()
            self.takes.clear()
        elif operation == "dequeue" or (operation == "remove" and key is None):
            self.takes.append(number)
        elif operation == "remove" and key is not None:
            if key in self.early:
                self.early.remove(key)
            elif self._drop(key) is not None:
                self.removed.append(key)
        else:
            raise Unproven("the transcript has an unknown queue operation")

    def deliver(self, key: str) -> None:
        """A row delivered the text *key*: that is one message, however it left the queue."""
        if key in self.removed:
            self.removed.remove(key)
            return
        number = self._drop(key)
        if number is None:
            return
        take = next((at for at in self.takes if at > number), None)
        if take is None:
            self.early.append(key)
        else:
            self.takes.remove(take)

    def waits(self) -> bool:
        """Is a message left that is no task notification? An open take took one of the
        messages held before it; which one is unknown, so a notification is assumed first."""
        left = list(self.held)
        for take in self.takes:
            before = [entry for entry in left if entry[0] < take]
            if before:
                left.remove(next((entry for entry in before if is_notice(entry[1])), before[0]))
        return any(not is_notice(key) for _number, key in left)


def _queue_waits(rows: list[dict[str, Any]]) -> bool:
    """Replay the prompt queue: is a message left that was not delivered?"""
    queue = _Queue()
    for number, row in enumerate(rows):
        if row.get("type") == "queue-operation":
            queue.operate(number, row.get("operation"), row.get("content"))
            continue
        key = _delivered_key(row)
        if key is not None:
            queue.deliver(key)
    return queue.waits()


def _started_work(row: dict[str, Any], disposable: Callable[[str], bool], timers: set[str]) -> bool:
    """Did *row* start an agent or a background task? (*timers*: the tool calls of the
    session's own waits and keep-warm timers so far; they are no work.)"""
    from .adapters import claude

    # pylint: disable=protected-access  # the one reader of these transcript shapes
    timers |= claude._keepwarm_tool_use_ids(row, disposable)
    if any(b.get("type") == "tool_use" and b.get("name") in _WORK_TOOLS for b in _blocks(row)):
        return True
    if claude._launched_task_id(row) is None:
        return False
    uses = claude._tool_result_use_ids(row)
    return not uses or not uses <= timers


def rows_refusal(rows: list[dict[str, Any]], session_id: str, anchor: str) -> str:
    """Why *rows* forbid the handoff: something new after the *anchor* row ("" = nothing)."""
    from . import inflight

    at = next((n for n, row in enumerate(rows) if row.get("uuid") == anchor), -1)
    if not anchor or at < 0:
        raise Unproven("the Stop block that asked is not in the transcript")
    disposable = inflight.own_wake_wait(session_id)
    timers: set[str] = set()
    for row in rows[at + 1 :]:
        if _typed(row):
            return PROMPT_CAME
        if row.get("type") == "queue-operation" and row.get("operation") == "enqueue":
            if not is_notice(row.get("content")):
                return "a message was queued after the Stop block"
        if _started_work(row, disposable, timers):
            return "an agent or a background task was started after the Stop block"
    return "a queued message is still unanswered" if _queue_waits(rows) else ""


def transcript_refusal(path: Path | None, session_id: str, anchor: str) -> str:
    """:func:`rows_refusal` of the transcript at *path*; unreadable is a refusal."""
    try:
        return rows_refusal(read_rows(path), session_id, anchor)
    except Unproven as exc:
        return str(exc)


# ------------------------------------------------------------------- facts and the box


def facts_refusal(failed_required: list[tuple[str, str]], doc: dict[str, Any] | None) -> str:
    """Why the frozen facts are no safe base for a handoff nobody asked for ("" = fine).

    A missing capture is fine: it saves the agents that a drain would end, and a planned
    break has nothing to drain (its Stop block tells the session not to run ``collect``).
    """
    from .handoff_facts import NO_CAPTURE  # pylint: disable=cyclic-import

    if failed_required:
        return f"the required facts provider {failed_required[0][0] or '?'} failed"
    facts = doc.get("facts") if isinstance(doc, dict) else None
    if not isinstance(facts, list):
        return "the facts snapshot is unreadable"
    for fact in facts:
        if not isinstance(fact, dict) or fact.get("kind") != "warning":
            continue
        fields = fact.get("fields")
        fields = fields if isinstance(fields, dict) else {}
        source = str(fields.get("source") or "")
        if source == "collector" and fields.get("message") == NO_CAPTURE:
            continue
        if source in ("collector", "handoff_facts") or _FACT_RE.search(
            f"{source} {fields.get('message') or ''}"
        ):
            return f"the facts source {source or '?'} warned"
    return ""


def _draft_check(session_id: str) -> DraftCheck:
    """The one screen read of all planned-break guards (a seam for the tests)."""
    from . import bridge_target

    return bridge_target.draft_check(bridge_target.default_deps(), session_id)


def box_refusal(check: DraftCheck) -> str:
    """Why *check* forbids the handoff ("" = the input box is proven empty)."""
    from .bridge_target import DRAFT_EMPTY

    if check.state == DRAFT_EMPTY:
        return ""
    return f"the input box is not proven empty ({check.state}: {check.reason})"


# --------------------------------------------------------------------- the test pause
#
# A test needs time to type into the box, or to flip the mode, between two checks. Without
# PAUSE_ENV in the environment of ``start -b`` nothing here waits or writes anything.


def _pause_seconds(raw: str) -> float:
    """*raw* as seconds within 0..:data:`PAUSE_MAX_SEC`; junk is 0 (no pause)."""
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return min(value, PAUSE_MAX_SEC) if value > 0 else 0.0  # NaN is no pause either


def read_pauses() -> dict[str, float]:
    """The pauses :data:`PAUSE_ENV` asks for: point → seconds (unset or unknown: none)."""
    found: dict[str, float] = {}
    for part in os.environ.get(PAUSE_ENV, "").split(","):
        point, sep, raw = part.strip().partition(":")
        seconds = _pause_seconds(raw) if sep else PAUSE_DEFAULT_SEC
        if point in PAUSE_POINTS and seconds:
            found[point] = seconds
    return found


def hold(session_id: str, transfer_id: str, point: str, seconds: float, beat: Any = None) -> None:
    """Wait *seconds* at *point*, with an events.log line before and after; *beat* is called
    every :data:`PAUSE_STEP_SEC` (the ``start`` heartbeat)."""
    from . import hooks

    say = f"transfer {transfer_id}: test pause ({PAUSE_ENV}) at {point}"
    hooks._log_event(  # pylint: disable=protected-access
        session_id, "break-pause", f"{say}: {seconds:g} s from now"
    )
    left = min(seconds, PAUSE_MAX_SEC)
    while left > 0:
        if beat is not None:
            beat()
        time.sleep(min(PAUSE_STEP_SEC, left))
        left -= PAUSE_STEP_SEC
    hooks._log_event(session_id, "break-pause", f"{say}: over")  # pylint: disable=protected-access


def _close_pause_path(transfer: Any) -> Path | None:
    stored = str(transfer.handoff_path or "")
    return Path(stored).with_name(f"{transfer.transfer_id}{PAUSE_SUFFIX}") if stored else None


def leave_close_pause(transfer: Any, seconds: float) -> None:
    """Ask *transfer*'s closer for one pause: the closer may run from the successor's tab,
    which has no :data:`PAUSE_ENV`. Best effort (a test then sees no pause line)."""
    path = _close_pause_path(transfer)
    if path is None:
        return
    try:
        path.write_text(f"{seconds:g}\n", encoding="utf-8")
    except OSError:
        pass


def take_close_pause(transfer: Any) -> float:
    """The seconds :func:`leave_close_pause` left for *transfer*, once (0 = no pause)."""
    path = _close_pause_path(transfer)
    if path is None:
        return 0.0
    try:
        raw = path.read_text(encoding="utf-8")
        path.unlink()  # the sweep's later closer never waits again
    except (OSError, ValueError):
        return 0.0
    return _pause_seconds(raw)


# ---------------------------------------------------------------------- the three points


@dataclass
class StartGuard:
    """One ``start -b`` call: what its admission needs, asked as often as it is needed."""

    policy: str
    session_id: str = ""
    transcript: Path | None = None
    anchor: str = ""
    facts: str = "the facts were not checked"  # facts_refusal's answer
    in_flight: Callable[[], str] = lambda: "the running work was not checked"
    pauses: dict[str, float] = field(default_factory=read_pauses)  # tests only

    def bind(self, session_id: str, transcript: Path | None, anchor: str) -> str:
        """Bind to the source; the first cheap check. *anchor*: the active transfer's stored
        one, else the last Stop block's (a later block must not hide an earlier reply)."""
        self.session_id, self.transcript = session_id, transcript
        why = mode_refusal(self.policy, self.session_id, starting=True)
        if why:
            return why
        try:
            self.anchor = anchor or find_anchor(read_rows(transcript))
        except Unproven as exc:
            return str(exc)
        return transcript_refusal(transcript, session_id, self.anchor)

    def refusal(self) -> str:
        """The full admission, cheap to dear ("" = go on). The transcript and the mode come
        again after the box: a message sent while the box was read leaves it empty."""
        return (
            mode_refusal(self.policy, self.session_id, starting=True)
            or self.facts
            or transcript_refusal(self.transcript, self.session_id, self.anchor)
            or self.in_flight()
            or box_refusal(_draft_check(self.session_id))
            or transcript_refusal(self.transcript, self.session_id, self.anchor)
            or mode_refusal(self.policy, self.session_id, starting=True)
        )


def accept_refusal(transfer: Any, transcript: Path | None) -> str:
    """The successor's check before its first ownership hook ("" = go on), inside the
    prompt hook's time budget; an ``unknown`` input box is read again."""
    from .bridge_target import DRAFT_UNKNOWN

    started = time.monotonic()
    source, anchor = transfer.source_session, transfer.break_anchor
    why = mode_refusal(transfer.break_policy, source) or transcript_refusal(
        transcript, source, anchor
    )
    if why:
        return why
    check = _draft_check(source)
    for _again in range(ACCEPT_READS - 1):
        if check.state != DRAFT_UNKNOWN:
            break
        time.sleep(ACCEPT_RETRY_SEC)
        if time.monotonic() - started > ACCEPT_READ_UNTIL_SEC:
            break
        check = _draft_check(source)
    why = (
        box_refusal(check)
        or transcript_refusal(transcript, source, anchor)
        or mode_refusal(transfer.break_policy, source)
    )
    if not why and time.monotonic() - started > ACCEPT_LIMIT_SEC:
        return "the checks took too long"
    return why


def close_refusal(transfer: Any) -> tuple[str, str]:
    """The closer's check directly before its signal: ``(code, reason)``, ``("", "")`` =
    close. The caller compares the transcript's identity after it."""
    why = mode_refusal(transfer.break_policy, transfer.source_session)
    if why:
        return "mode", why
    why = box_refusal(_draft_check(transfer.source_session))
    return ("draft", why) if why else ("", "")
