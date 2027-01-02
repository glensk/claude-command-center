#!/usr/bin/env python3
"""In-flight work detector — what a session still has running, by evidence.

ONE implementation for both consumers: ``ccc switch-account`` refuses to relaunch a
session while :func:`background_work` returns reasons, and ``ccc continue-session``
(the handoff, tp#1300) drains on the same verdict and lists every item it found so the
successor can relaunch agents from their continuation capsules and restart shells.

Evidence (pinned by ``tests/fixtures/inflight/``, see ``tests/test_inflight.py``):

* the transcript's structured launch / completion records
  (``adapters.claude.background_work_split``) — a background agent or Bash task is in
  flight from its launch record until its ``<task-notification>`` (or a successful
  ``TaskStop``) reaches the parent transcript;
* the process tree under the live ``claude`` pid — a child ``claude`` program (a
  subagent process) and Bash-tool shells, whose argv embeds the command as
  ``eval '<command>'``;
* the store's SubagentStart/SubagentStop counter, which covers an in-process agent
  before its launch record is written.

Unknown is never clear: an unreadable transcript, an unmatched shell or a child
``claude`` all keep :attr:`Inventory.clear` false. Keep-warm timers are listed (to be
stopped) but never block. A caller may name more disposable Bash commands through the
*disposable_shell* predicate (default ``None``: nothing else is disposable):
``ccc close -A`` passes :func:`staff_doorbell` (tp#1790) and ``ccc continue-session``
passes :func:`own_wake_wait`, the session's own ``tp wake-wait`` doorbell (tp#2557).
``start -X`` alone also passes *ended_agents*: a shell that a provably ended subagent left
behind (:mod:`ended_agents`) is listed as :data:`KIND_ORPHAN` and does not block.
Stdlib-only at import time:
``cli`` imports this module on every invocation, hot paths included.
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
import shlex
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters.claude import ClaudeAdapter

KIND_SUBAGENT = "subagent"
KIND_SHELL = "shell"
KIND_KEEPWARM = "keepwarm"
KIND_UNKNOWN = "unknown"
KIND_ORPHAN = "orphan"  # a shell of an ended subagent: listed, never a veto (``start -X``)

# The SubagentStart/SubagentStop counter only covers the short window between a subagent's
# start and its launch record reaching the transcript. A subagent killed with TaskStop never
# fires SubagentStop, so the counter's excess over the transcript's running agents is
# trusted only while the latest SubagentStart is younger than this.
SUBAGENT_COUNTER_GRACE_S = 120

# The veto reasons a process-table walk gives (only a readable ``ps`` produces the first
# two) and the one a failed read gives (tp#2172 C8/C9).
REASON_CHILD_CLAUDE = "a child claude process (subagent) is running"
REASON_BG_SHELL = "a background Bash task shell is running"
PROCESS_REASONS = (REASON_CHILD_CLAUDE, REASON_BG_SHELL)
REASON_PS_UNREADABLE = (
    "the process table could not be read (ps failed or timed out) — background state unknown"
)

# The Bash tool's shell embeds the command as ``eval '<command>' < /dev/null && pwd -P …``
# with every single quote inside written as ``'\''`` (older Claude Code) or ``'"'"'``
# (current Claude Code, tp#2187).
_EVAL_RE = re.compile(r"""\beval '((?:[^']|'\\''|'"'"')*)' < /dev/null""")
_QUOTE_ESCAPE_RE = re.compile(r"""'\\''|'"'"'""")

# A blocking item's command as the drain / ``start`` refusal prints it (tp#2187): one line,
# at most this wide, every ``NAME=value`` assignment's value masked.
BRIEF_WIDTH = 100
_ASSIGNMENT_RE = re.compile(r"""(?<![\w./:?&=-])([A-Za-z_]\w*)=(?:"[^"]*"|'[^']*'|[^\s;&|]*)""")

# Only the tail is scanned, as in ``adapters.claude.background_work_split``.
_TAIL_BYTES = 32 * 1024 * 1024

# A staff doorbell (llm-staff's ``keep-warm-guard.py`` ``DOORBELL_RE``, plus ``watch``):
# ``[VAR=val ...] [cd DIR &&] [VAR=val ...] [path/]staff[.py] wait|watch ARGS
# [| tail|head COUNT]``, nothing chained after it (``2>&1`` allowed).
_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s;&|'"])+"""
_ASSIGN = rf"[A-Za-z_]\w*=(?:{_WORD})?\s+"
_COUNT_ARG = r"(?:-[nc]\s*\+?\d+|--(?:lines|bytes)=\+?\d+|-\d+)"
_TRIM_PIPE = rf"(?:\|\s*(?:tail|head)(?:\s+{_COUNT_ARG})*\s*)?"
_DOORBELL_RE = re.compile(
    rf"^\s*(?:{_ASSIGN})*(?:cd\s+{_WORD}\s*&&\s*)?(?:{_ASSIGN})*"
    r"(?:[^\s;&|'\"]*/)?staff(?:\.py)?\s+(?:wait|watch)"
    r"(?P<args>(?:\s(?:[^;&|\n]|\d?>&\d)*)?)\s*"
    rf"{_TRIM_PIPE}$"
)


@dataclass
class Item:  # pylint: disable=too-many-instance-attributes
    """One piece of in-flight work and what is known about it."""

    kind: str
    id: str
    description: str = ""
    command: str = ""
    cwd: str = ""
    agent_type: str = ""
    transcript: str = ""
    pid: int = 0

    def to_dict(self) -> dict[str, Any]:
        """The JSON shape ``ccc continue-session state -j`` prints."""
        return asdict(self)


@dataclass
class Inventory:
    """Every in-flight item plus the veto reasons; ``clear`` iff there are no reasons."""

    items: list[Item] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    # Counter excess older than the grace window: ignored for the verdict, and the caller
    # resets the store counter (not part of ``to_dict``).
    stale_counter: int = 0
    # The store counter and start stamp the verdict was made on: a reset clears only these.
    judged_counter: tuple[int, int | None] = (0, None)
    # :func:`drain`: the processes its last readable process-table walk saw running (process
    # reasons + unknown processes); kept across polls whose ``ps`` failed (not in ``to_dict``).
    seen_running: list[str] = field(default_factory=list)

    @property
    def clear(self) -> bool:
        """True when nothing blocks a relaunch or a handoff."""
        return not self.reasons

    @property
    def ps_unknown_only(self) -> bool:
        """True when the one veto is an unreadable process table (tp#2172 C9).

        The transcript (pending shells / agents), the store counter and every process seen
        running found nothing: only "could not read ``ps``" is left. ``start -D`` proceeds
        on it once its budget is spent; any other reason still vetoes.
        """
        return (
            self.reasons == [REASON_PS_UNREADABLE]
            and not self.seen_running
            and not self.unknown_processes()
        )

    def unknown_processes(self) -> list[str]:
        """``pid:N untracked shell: <command>`` for each unknown process (tp#2187)."""
        return [
            f"{item.id} {item_detail(item.to_dict())}"
            for item in self.items
            if item.kind == KIND_UNKNOWN and item.pid > 0
        ]

    def orphans(self) -> list[str]:
        """``pid:N shell of ended subagent X: <command>`` for each :data:`KIND_ORPHAN`."""
        return [
            f"{item.id} {item_detail(item.to_dict())}"
            for item in self.items
            if item.kind == KIND_ORPHAN
        ]

    def still_running(self) -> list[str]:
        """Each item that counts as work, as ``<kind> <id> (<what it is>)``."""
        return [
            f"{item.kind} {item.id} ({item_detail(item.to_dict()) or 'no description'})"
            for item in self.items
            if item.kind not in (KIND_KEEPWARM, KIND_ORPHAN)
        ]

    def to_dict(self) -> dict[str, Any]:
        """JSON shape: ``{"clear", "reasons", "items"}``."""
        return {
            "clear": self.clear,
            "reasons": list(self.reasons),
            "items": [item.to_dict() for item in self.items],
        }


def counter_split(
    transcript: Any,
    active_subagents: int,
    subagent_started_at: int | None = None,
    now_ms: int | None = None,
) -> tuple[int, int]:
    """``(fresh, stale)`` excess of the store counter over the transcript's running agents.

    The excess is *fresh* (a launch record may still be on its way) while the latest
    SubagentStart, *subagent_started_at* (epoch ms), is younger than
    :data:`SUBAGENT_COUNTER_GRACE_S`; older, it is *stale* (an agent stopped without a
    SubagentStop). A missing timestamp counts as fresh: fail closed.
    """
    if active_subagents <= 0:
        return 0, 0
    agents = 0
    if isinstance(transcript, Path):
        agents = sum(1 for item in _transcript_items(transcript) if item.kind == KIND_SUBAGENT)
    excess = active_subagents - agents
    if excess <= 0:
        return 0, 0
    if subagent_started_at is None or subagent_started_at <= 0:
        return excess, 0
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    if now - subagent_started_at < SUBAGENT_COUNTER_GRACE_S * 1000:
        return excess, 0
    return 0, excess


#: No transcript was found, so its launch/completion records are unknown.
REASON_NO_TRANSCRIPT = "the session transcript could not be located — background state unknown"


def background_work(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    live_pid: int,
    transcript: Any,
    ignore: frozenset[int] = frozenset(),
    *,
    active_subagents: int = 0,
    keepwarm: list[str] | None = None,
    subagent_started_at: int | None = None,
    now_ms: int | None = None,
    disposable_shell: Callable[[str], bool] | None = None,
) -> list[str]:
    """Why the session must NOT be relaunched yet: background work still in flight, by evidence.

    Process tree (a child claude = subagent, a background Bash-tool shell) plus the
    transcript's structured launch/completion records
    (``adapters.claude.pending_background_work``) plus *active_subagents*, the store's
    SubagentStart/SubagentStop counter (``Store.active_subagents``) — an IN-PROCESS
    Agent-tool subagent runs inside the session's own process, so it shows up in neither
    of the first two until its launch record reaches the transcript. An unreadable
    transcript is a reason too — unknown is refused, never assumed clear. Empty ⇒ clear to
    switch. *ignore* is the caller's own process ancestry when it runs inside the session
    (the ``!`` prefix's Bash-tool shell must not veto the very command it is running).
    Keep-warm timers (``adapters.claude.is_keepwarm_command``) never count — they are
    disposable and the successor's own keep-warm guard arms its own timer; nothing is
    handed over (tp#1511). Their transcript ids are appended to
    *keepwarm* when the caller passes a list. Only the counter's excess over the transcript's
    running agents counts, and only while the latest SubagentStart (*subagent_started_at*,
    epoch ms) is within :data:`SUBAGENT_COUNTER_GRACE_S` (see :func:`counter_split`).
    *disposable_shell* (close-only, default ``None``) names more disposable Bash commands,
    on both signals, handled like keep-warm timers (:func:`staff_doorbell`, tp#1790).
    """
    from .adapters.claude import veto_ps_reads

    with veto_ps_reads():
        return _background_work(
            adapter,
            live_pid,
            transcript,
            ignore,
            active_subagents=active_subagents,
            keepwarm=keepwarm,
            subagent_started_at=subagent_started_at,
            now_ms=now_ms,
            disposable_shell=disposable_shell,
        )


def _background_work(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    live_pid: int,
    transcript: Any,
    ignore: frozenset[int],
    *,
    active_subagents: int,
    keepwarm: list[str] | None,
    subagent_started_at: int | None,
    now_ms: int | None,
    disposable_shell: Callable[[str], bool] | None,
) -> list[str]:
    """:func:`background_work`'s body, run inside one veto ``ps`` pass."""
    from .adapters.claude import background_work_split

    reasons: list[str] = []
    fresh, _stale = counter_split(transcript, active_subagents, subagent_started_at, now_ms)
    if fresh > 0:
        reasons.append(
            f"{fresh} in-process subagent(s) still running (SubagentStart/SubagentStop counter)"
        )
    if live_pid > 0:
        if adapter.has_subagent(live_pid, ignore):
            reasons.append(REASON_CHILD_CLAUDE)
        # The close-only exemption is passed only when set: every other caller's probe is
        # exactly today's call (an adapter stub without the parameter keeps working).
        extra = {"disposable_shell": disposable_shell} if disposable_shell is not None else {}
        if adapter.has_background_task(live_pid, ignore, skip_keepwarm=True, **extra):
            reasons.append(REASON_BG_SHELL)
        # tp#2172 C8: an unreadable process table walked as empty is UNKNOWN, never idle
        # (an adapter stub without the probe keeps today's behaviour).
        scan_failed = getattr(adapter, "process_scan_failed", None)
        if callable(scan_failed) and scan_failed() is True:
            reasons.append(REASON_PS_UNREADABLE)
    if transcript is None:
        reasons.append(REASON_NO_TRANSCRIPT)
    else:
        split = background_work_split(transcript, disposable_shell)
        if split is None:
            reasons.append(
                "the session transcript is unreadable/malformed — background state unknown"
            )
        else:
            pending, timers = split
            if pending:
                reasons.append("background task(s) not yet reported back: " + ", ".join(pending))
            if keepwarm is not None:
                keepwarm.extend(timers)
    return reasons


def doorbell_agent(command: str) -> str | None:
    """The agent a staff doorbell command (``staff wait|watch -a A``) waits for, else ``None``.

    Anchored on the command word like llm-staff's ``keep-warm-guard.py``: ``echo staff
    wait`` or a chained command is no doorbell. The agent must be named explicitly (``-a A``,
    ``-aA``, ``--agent A``, ``--agent=A``; the last one wins, as in argparse) — a doorbell
    relying on ``$STAFF_AGENT`` names none. A command substitution, a backtick or an
    unparsable argument list is no doorbell (fail closed).
    """
    match = _DOORBELL_RE.match(command)
    if match is None:
        return None
    args = match.group("args")
    if "`" in args or "$(" in args or "<(" in args or ">(" in args:
        return None
    try:
        words = shlex.split(args)
    except ValueError:
        return None
    agent: str | None = None
    for index, word in enumerate(words):
        if word in ("-a", "--agent"):
            agent = words[index + 1] if index + 1 < len(words) else None
        elif word.startswith("--agent="):
            agent = word.split("=", 1)[1]
        elif word.startswith("-a") and not word.startswith("--"):
            agent = word[2:]
    return agent or None


def staff_doorbell(agent: str) -> Callable[[str], bool]:
    """A *disposable_shell* predicate: the Bash command is *agent*'s staff doorbell.

    ``ccc close -A`` (tp#1790) passes it: an idle staff session always holds its
    doorbell (``staff wait -a A`` / ``staff watch -a A``), which is no work. Another
    agent's doorbell, or any other shell, still counts.
    """
    want = (agent or "").strip()

    def disposable(command: str) -> bool:
        return bool(want) and doorbell_agent(command) == want

    return disposable


# ``[path/]tp[.py] wake-wait|wake wait WORDS [2>&1]``: a closed grammar (tp#2557), see
# :func:`wake_wait_session`.
_WAKE_WAIT_PROG_RE = re.compile(r"(?:\S*/)?tp(?:\.py)?")
_WAKE_WAIT_TRAILER_RE = re.compile(r"\s2>&1$")
_WAKE_WAIT_FORBIDDEN = frozenset(";&|\n\r$`<>()")
_DIGITS_RE = re.compile(r"\d+")


def _plain_words(command: str) -> list[str]:
    """The words of ONE plain command, a trailing ``2>&1`` dropped; ``[]`` for anything
    chained, substituted, redirected, multi-line or unparsable."""
    text = command.strip()
    trailer = _WAKE_WAIT_TRAILER_RE.search(text)
    if trailer is not None:
        text = text[: trailer.start()].rstrip()
    if any(char in _WAKE_WAIT_FORBIDDEN for char in text):
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return []


def wake_wait_session(command: str) -> str | None:
    """The session a ``tp wake-wait`` doorbell command waits for, else ``None``.

    A CLOSED grammar (fail closed): the whole stripped command is ``[path/]tp[.py]
    wake-wait``, or ``wake wait`` in the new spelling, followed only by ``-S X`` / ``-SX``
    / ``--session X`` / ``--session=X`` (the last one wins), ``-t N`` / ``-tN`` /
    ``--timeout N`` / ``--timeout=N`` (*N* digits; ``--seconds`` is the same flag),
    ``-j`` / ``--json`` and a trailing ``2>&1``. Any other word (argparse
    abbreviations, combined short flags), a leading assignment or ``cd … &&``, any of
    ``; & | $ ` < > ( )`` or a newline outside that trailer, a ``shlex`` error or no
    session is ``None``.
    """
    words = _plain_words(command)
    if len(words) < 2 or not _WAKE_WAIT_PROG_RE.fullmatch(words[0]):
        return None
    if words[1] == "wake-wait":
        return _wake_wait_args(words[2:])
    if words[1:3] == ["wake", "wait"]:
        return _wake_wait_args(words[3:])
    return None


def _wake_wait_value(value: str | None, digits: bool) -> str | None:
    """A flag's value, ``None`` when missing, empty, flag-like or (for *digits*) not digits."""
    if not value or value.startswith("-"):
        return None
    if digits and not _DIGITS_RE.fullmatch(value):
        return None
    return value


def _wake_wait_args(words: list[str]) -> str | None:
    """:func:`wake_wait_session`'s word grammar after ``wake-wait``; the last ``-S`` wins."""
    session: str | None = None
    index = 0
    while index < len(words):
        word = words[index]
        nxt = words[index + 1] if index + 1 < len(words) else None
        if word in ("-j", "--json"):
            index += 1
            continue
        if word in ("-S", "--session", "-t", "--timeout", "--seconds"):
            value = _wake_wait_value(nxt, digits=word not in ("-S", "--session"))
            index += 2
        elif word.startswith("--session="):
            value = _wake_wait_value(word.split("=", 1)[1], digits=False)
            word = "--session"
            index += 1
        elif word.startswith(("--timeout=", "--seconds=")):
            value = _wake_wait_value(word.split("=", 1)[1], digits=True)
            index += 1
        elif word.startswith("-S") and len(word) > 2:
            value = _wake_wait_value(word[2:], digits=False)
            word = "-S"
            index += 1
        elif word.startswith("-t") and len(word) > 2 and not word.startswith("--"):
            value = _wake_wait_value(word[2:], digits=True)
            index += 1
        else:
            return None
        if value is None:
            return None
        if word in ("-S", "--session"):
            session = value
    return session


def own_wake_wait(session_id: str) -> Callable[[str], bool]:
    """A *disposable_shell* predicate: the Bash command is *session_id*'s own doorbell.

    ``ccc continue-session`` (tp#2557) passes it: tp supersedes that waiter at the
    handoff and re-pends its wakes, and the successor arms its own. Only the full,
    literal own id counts (:func:`wake_wait_session`); another session's waiter, a
    ``$VAR`` form or any other shell still counts.
    """
    want = (session_id or "").strip()

    def disposable(command: str) -> bool:
        return bool(want) and wake_wait_session(command) == want

    return disposable


# The keep-warm timer as its Stop hook demands it, and the program it execs.
_KEEPWARM_PROG_RE = re.compile(r"\S*/\.claude[\w.-]*/hooks/cc-keepwarm\.sh")
_KEEPWARM_GUARD_RE = re.compile(r"\S*/\.claude[\w.-]*/hooks/keep-warm-guard\.py")
_PYTHON_RE = re.compile(r"(?:\S*/)?python3?(?:\.\d+)?")


def _own_keepwarm(command: str, session_id: str) -> bool:
    """*command* is exactly *session_id*'s keep-warm timer (closed grammar, fail closed):
    ``<.claude*/hooks>/cc-keepwarm.sh [SECONDS [TRANSCRIPT]] [-u UNTIL]``, or ``[python3]
    <.claude*/hooks>/keep-warm-guard.py -T SECONDS [TRANSCRIPT] [-u UNTIL]``. A transcript
    must be the session's own (``<session id>.jsonl``)."""
    words = _plain_words(command)
    if words and _PYTHON_RE.fullmatch(words[0]):
        words = words[1:]
        if not words or not _KEEPWARM_GUARD_RE.fullmatch(words[0]):
            return False
    if not words:
        return False
    args = words[1:]
    if _KEEPWARM_GUARD_RE.fullmatch(words[0]):
        if len(args) < 2 or args[0] != "-T":
            return False
        args = args[1:]
    elif not _KEEPWARM_PROG_RE.fullmatch(words[0]):
        return False
    if len(args) >= 2 and args[-2] in ("-u", "--until") and not args[-1].startswith("-"):
        args = args[:-2]
    if len(args) > 2 or (args and not _DIGITS_RE.fullmatch(args[0])):
        return False
    return len(args) < 2 or Path(args[1]).name == f"{session_id}.jsonl"


def pure_wait(session_id: str, *, doorbell: bool = True) -> Callable[[str], bool]:
    """A *disposable_shell* predicate: the Bash command only WAITS for *session_id* — its
    own ``tp wake-wait`` doorbell (:func:`own_wake_wait`) or its own keep-warm timer
    (:func:`_own_keepwarm`). The restart park closes or reopens a session over these.
    Unlike ``is_keepwarm_command`` (the marker anywhere), a chained command is no wait.
    *doorbell* ``False``: only the timer."""
    want = (session_id or "").strip()
    rings = own_wake_wait(want if doorbell else "")

    def disposable(command: str) -> bool:
        return bool(want) and (rings(command) or _own_keepwarm(command, want))

    return disposable


def beyond_waits(inv: Inventory, waits: Callable[[str], bool]) -> list[str]:
    """Every item of *inv* that is no pure wait (*waits*: :func:`pure_wait`), as
    ``<id>: <what it is>``: also a shell the keep-warm marker alone made disposable, and a
    shell whose command is unknown."""
    found = []
    for item in inv.items:
        shell = item.kind in (KIND_SHELL, KIND_KEEPWARM) or (
            item.kind == KIND_UNKNOWN and item.pid > 0
        )
        if shell and waits(item.command):
            continue
        detail = item_detail(item.to_dict())
        if item.kind in (KIND_SHELL, KIND_KEEPWARM) and item.command:
            detail = brief_command(item.command)
        found.append(f"{item.id}: {detail or 'command unknown'}")
    return found


def shell_command_from_argv(argv: str) -> str | None:
    """The command a Bash-tool shell runs, unquoted from its ``eval '…'``; else ``None``."""
    match = _EVAL_RE.search(argv)
    if match is None:
        return None
    return _QUOTE_ESCAPE_RE.sub("'", match.group(1))


def brief_command(command: str, width: int = BRIEF_WIDTH) -> str:
    """*command* on one line, assignment values masked (``NAME=…``), cut to *width* chars."""
    text = " ".join(_ASSIGNMENT_RE.sub(r"\1=…", command).split())
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def item_detail(item: dict[str, Any]) -> str:
    """How an :meth:`Item.to_dict` is described in a listing.

    An unknown process (an untracked shell, a child claude) also names its command, via
    :func:`brief_command`, so a blocked session need not run ``ps`` to see it (tp#2187).
    """
    if item.get("kind") in (KIND_UNKNOWN, KIND_ORPHAN) and item.get("command"):
        return f"{item.get('description') or 'process'}: {brief_command(str(item['command']))}"
    return str(item.get("description") or item.get("command") or item.get("agent_type") or "")


@dataclass
class _Launch:
    """One background launch read from the transcript."""

    task_id: str
    is_agent: bool
    tool_use_id: str = ""
    cwd: str = ""


def _transcript_records(transcript: Path) -> list[dict[str, Any]]:
    """The tail's parseable dict records (details only; the verdict is the adapter's)."""
    try:
        with transcript.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            raw = handle.read()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _launch_details(
    records: list[dict[str, Any]],
) -> tuple[dict[str, _Launch], dict[str, dict[str, Any]]]:
    """``(task id → launch, tool_use id → tool_use input)`` from *records*."""
    launches: dict[str, _Launch] = {}
    uses: dict[str, dict[str, Any]] = {}
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        for block in blocks:
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                params = block.get("input")
                uses[block["id"]] = params if isinstance(params, dict) else {}
        result = record.get("toolUseResult")
        if not isinstance(result, dict):
            continue
        task_id = result.get("backgroundTaskId")
        is_agent = False
        if not (isinstance(task_id, str) and task_id) and result.get("status") == "async_launched":
            task_id, is_agent = result.get("agentId"), True
        if not (isinstance(task_id, str) and task_id) or task_id in launches:
            continue
        use_id = next(
            (
                str(b.get("tool_use_id"))
                for b in blocks
                if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)
            ),
            "",
        )
        launches[task_id] = _Launch(task_id, is_agent, use_id, str(record.get("cwd") or ""))
    return launches, uses


def _subagent_meta(transcript: Path, agent_id: str) -> tuple[dict[str, Any], str]:
    """``(meta.json dict, subagent jsonl path)`` for *agent_id* of *transcript*'s session."""
    base = transcript.parent / transcript.stem / "subagents"
    jsonl = base / f"agent-{agent_id}.jsonl"
    try:
        meta = json.loads((base / f"agent-{agent_id}.meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    return (meta if isinstance(meta, dict) else {}), (str(jsonl) if jsonl.exists() else "")


def _transcript_items(
    transcript: Path, disposable_shell: Callable[[str], bool] | None = None
) -> list[Item]:
    """In-flight items from the transcript (the adapter's verdict, enriched with details).

    A task *disposable_shell* accepts is listed as :data:`KIND_KEEPWARM` (disposable).
    """
    from .adapters.claude import background_work_split

    split = background_work_split(transcript, disposable_shell)
    if split is None:
        return []
    pending, timers = split
    launches, uses = _launch_details(_transcript_records(transcript))
    items: list[Item] = []
    for task_id in [*pending, *timers]:
        launch = launches.get(task_id, _Launch(task_id, False))
        params = uses.get(launch.tool_use_id, {})
        description = str(params.get("description") or "")
        if task_id in timers:
            items.append(
                Item(KIND_KEEPWARM, task_id, description, str(params.get("command") or ""))
            )
        elif launch.is_agent:
            meta, jsonl = _subagent_meta(transcript, task_id)
            items.append(
                Item(
                    KIND_SUBAGENT,
                    task_id,
                    str(meta.get("description") or description),
                    cwd=launch.cwd,
                    agent_type=str(meta.get("agentType") or params.get("subagent_type") or ""),
                    transcript=jsonl,
                )
            )
        else:
            items.append(
                Item(
                    KIND_SHELL,
                    task_id,
                    description,
                    str(params.get("command") or ""),
                    cwd=launch.cwd,
                )
            )
    return items


def _process_items(live_pid: int, ignore: frozenset[int], known: list[Item]) -> list[Item]:
    """Child processes of *live_pid*: match shells to *known* items, the rest are unknown."""
    # pylint: disable=protected-access  # the adapter's cached ``ps`` scan is the one source
    from .adapters import claude as claude_adapter

    if live_pid <= 0:
        return []
    children = claude_adapter._children_map()
    unmatched = [item for item in known if item.kind in (KIND_SHELL, KIND_KEEPWARM)]
    unknown: list[Item] = []
    seen: set[int] = set(ignore)
    stack = [live_pid]
    while stack:
        parent = stack.pop()
        for child_pid, command in sorted(children.get(parent, [])):
            if child_pid in seen:
                continue
            seen.add(child_pid)
            if claude_adapter._is_claude_program(command):
                unknown.append(
                    Item(
                        KIND_UNKNOWN,
                        f"pid:{child_pid}",
                        "child claude process",
                        command,
                        pid=child_pid,
                    )
                )
                continue
            if claude_adapter._BG_SHELL_SIGNATURE in command:
                shell = shell_command_from_argv(command)
                match = next((i for i in unmatched if shell and i.command == shell), None)
                if match is not None:
                    match.pid = child_pid
                    unmatched.remove(match)
                else:
                    unknown.append(
                        Item(
                            KIND_UNKNOWN,
                            f"pid:{child_pid}",
                            "untracked shell",
                            shell or command,
                            pid=child_pid,
                        )
                    )
                continue
            stack.append(child_pid)
    return unknown


def _set_orphans_apart(live_pid: int, transcript: Path, items: list[Item]) -> frozenset[int]:
    """Turn *items*' untracked shells of ended subagents into :data:`KIND_ORPHAN`; their pids.

    A shell with a ``claude`` process below it stays a veto: that may be work of its own.
    """
    # pylint: disable=protected-access  # the adapter's cached ``ps`` scan is the one source
    from .adapters import claude as claude_adapter
    from .ended_agents import ended_agent_shells

    children = claude_adapter._children_map()
    argv = {pid: command for kids in children.values() for pid, command in kids}
    untracked = {
        item.pid: item
        for item in items
        if item.kind == KIND_UNKNOWN
        and item.pid > 0
        and claude_adapter._BG_SHELL_SIGNATURE in argv.get(item.pid, "")
        and not claude_adapter._is_claude_program(argv[item.pid])
        and not _claude_below(item.pid, children)
    }
    if live_pid <= 0 or not untracked:
        return frozenset()
    found = ended_agent_shells(transcript, {pid: argv[pid] for pid in untracked})
    for pid, shell in found.items():
        item = untracked[pid]
        item.kind, item.command, item.transcript = KIND_ORPHAN, shell.command, shell.transcript
        item.description = f"shell of ended subagent {shell.agent_id}"
    return frozenset(found)


def _claude_below(pid: int, children: dict[int, list[tuple[int, str]]]) -> bool:
    """Whether a ``claude`` program runs anywhere below *pid*."""
    from .adapters.claude import _is_claude_program

    seen, stack = {pid}, [pid]
    while stack:
        for child, command in children.get(stack.pop(), []):
            if _is_claude_program(command):
                return True
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return False


def inventory(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    live_pid: int,
    transcript: Path | None,
    ignore: frozenset[int] = frozenset(),
    *,
    active_subagents: int = 0,
    subagent_started_at: int | None = None,
    now_ms: int | None = None,
    disposable_shell: Callable[[str], bool] | None = None,
    ended_agents: bool = False,
) -> Inventory:
    """Classify every in-flight item of a session; reasons are :func:`background_work`'s.

    *disposable_shell* is the close-only exemption (:func:`background_work`).
    *ended_agents* (``continue-session start -X`` only) lists a shell left behind by a
    provably ended subagent as :data:`KIND_ORPHAN`, which is no reason (tp#3937). The whole
    classification is one veto ``ps`` pass (``adapters.claude.veto_ps_reads``, tp#2172 C9).
    """
    from .adapters.claude import veto_ps_reads

    with veto_ps_reads():
        return _inventory(
            adapter,
            live_pid,
            transcript,
            ignore,
            active_subagents=active_subagents,
            subagent_started_at=subagent_started_at,
            now_ms=now_ms,
            disposable_shell=disposable_shell,
            ended_agents=ended_agents,
        )


def _inventory(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    live_pid: int,
    transcript: Path | None,
    ignore: frozenset[int],
    *,
    active_subagents: int,
    subagent_started_at: int | None,
    now_ms: int | None,
    disposable_shell: Callable[[str], bool] | None,
    ended_agents: bool,
) -> Inventory:
    """:func:`inventory`'s body, run inside one veto ``ps`` pass."""
    items = _transcript_items(transcript, disposable_shell) if transcript is not None else []
    items += _process_items(live_pid, ignore, items)
    if ended_agents and transcript is not None:  # both process signals skip the same pids
        ignore |= _set_orphans_apart(live_pid, transcript, items)
    fresh, stale = counter_split(transcript, active_subagents, subagent_started_at, now_ms)
    if fresh > 0:
        items.append(
            Item(
                KIND_UNKNOWN,
                "subagents:counter",
                f"{fresh} subagent(s) counted by the store with no launch record yet",
            )
        )
    reasons = background_work(
        adapter,
        live_pid,
        transcript,
        ignore,
        active_subagents=active_subagents,
        subagent_started_at=subagent_started_at,
        now_ms=now_ms,
        disposable_shell=disposable_shell,
    )
    return Inventory(
        items=items,
        reasons=reasons,
        stale_counter=stale,
        judged_counter=(active_subagents, subagent_started_at),
    )


def drain(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    live_pid: int,
    transcript: Path | None,
    *,
    timeout: float,
    poll: float = 3.0,
    ignore: frozenset[int] = frozenset(),
    active_subagents: Callable[[], int] | None = None,
    subagent_started_at: Callable[[], int | None] | None = None,
    on_stale_counter: Callable[[Inventory], bool] | None = None,
    disposable_shell: Callable[[str], bool] | None = None,
    ended_agents: bool = False,
) -> tuple[bool, Inventory]:
    """Poll :func:`inventory` until clear (``True``) or *timeout* seconds pass (``False``).

    *poll* below 3 s gains nothing: the adapter caches the process table for 3 s.
    *active_subagents* and *subagent_started_at* are re-read on every poll (the store
    counter moves); *on_stale_counter* gets each inventory with a stale excess. ``False`` from
    it: the counter moved after the verdict, so the inventory is taken again at once.
    The returned inventory's ``seen_running`` holds what the last poll with a readable
    process table saw running (a poll whose ``ps`` failed and saw nothing keeps it).
    *disposable_shell* goes to every poll (:func:`inventory`; ``continue-session`` passes
    :func:`own_wake_wait`), and so does *ended_agents*.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    seen: list[str] = []
    while True:
        count = active_subagents() if active_subagents is not None else 0
        started = subagent_started_at() if subagent_started_at is not None else None
        inv = inventory(
            adapter,
            live_pid,
            transcript,
            ignore,
            active_subagents=count,
            subagent_started_at=started,
            disposable_shell=disposable_shell,
            ended_agents=ended_agents,
        )
        if inv.stale_counter and on_stale_counter is not None and not on_stale_counter(inv):
            continue
        observed = [r for r in inv.reasons if r in PROCESS_REASONS] + inv.unknown_processes()
        if observed or REASON_PS_UNREADABLE not in inv.reasons:
            seen = observed
        inv.seen_running = list(seen)
        if inv.clear:
            return True, inv
        if time.monotonic() >= deadline:
            return False, inv
        time.sleep(max(0.0, poll))
