"""Claude Code adapter.

This is the *only* module that reads Claude Code's internal, undocumented
on-disk layout, so a future Claude Code change can break at most this file:

* live registry: ``$CLAUDE_HOME/sessions/<pid>.json``
  (fields: pid, sessionId, cwd, kind, status, name?, agent?, *At timestamps)
* transcripts:   ``$CLAUDE_HOME/projects/<cwd-with-slashes-as-dashes>/<id>.jsonl``

``probe()`` lets callers detect a layout change and degrade gracefully.
"""

# pylint: disable=too-many-lines  # the one reader of Claude Code's on-disk layout, by design

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .. import config, livestatus, psprefetch

# The registry parse, pid probe, transcript tail and halt rules live in the stdlib-only
# `livestatus` (the lean `ccc statusline` path, tp#1806 B2); the private names stay here.
from ..livestatus import HALT_TAIL_BYTES as _HALT_TAIL_BYTES
from ..livestatus import (  # noqa: F401  # pylint: disable=unused-import  # handoff_capped
    RATE_LIMIT_RE as _RATE_LIMIT_RE,
)
from ..livestatus import assistant_text as _assistant_text
from ..livestatus import pid_alive as _pid_alive
from ..models import (
    CODEX_WORKFLOW_NAME,
    EFFORT_LEVELS,
    LiveSession,
    SessionEvent,
    TranscriptScan,
    now_ms,
)
from ..session_continue import parse_limit_message
from ..snapshot import PS_TIMEOUT_SEC, PsFailed, ps_failed

# A genuine invocation of the Codex workflow records the slash command as a
# ``<command-name>/codex-implement-task-and-claude-review`` tag in the transcript.
# Matching the BARE name is far too loose: the workflow's name also appears in every
# session's injected ``skill_listing`` attachment (the available-skills list) and in
# this repo's AGENTS.md prose — so a bare-substring scan badges EVERY session as a
# Codex-workflow session. The ``<command-name>/`` prefix is present only on an actual
# invocation (verified: absent from skill_listing records and doc prose).
_CODEX_WORKFLOW_MARKER = f"<command-name>/{CODEX_WORKFLOW_NAME}"

# Short-lived cache of the process tree (ppid -> [(pid, command)]) so all the
# per-session has_subagent() calls in one TUI refresh share a single `ps` scan.
_PROC_CACHE: dict[str, object] = {"ts": 0.0, "map": {}, "failed_at": None, "veto": False}
#: How long a failed ``ps`` read keeps :meth:`ClaudeAdapter.process_scan_failed` true: one
#: veto pass reads the table several times (cache 3 s, a read up to 5 s), and any read
#: of the pass that failed makes the whole pass unknown (tp#2172 C8).
_PS_FAILURE_WINDOW_S = 15.0
#: A display read (a TUI refresh, the reconcile pass) gives ``ps`` this long, no retry.
_DISPLAY_PS_TIMEOUT_S = psprefetch.DISPLAY_TIMEOUT_S
#: A veto read (:func:`veto_ps_reads`): ``snapshot.read_ps``'s timeout and one retry — at
#: load ~80 one ``ps -Ao pid=,ppid=,command=`` took 15.4 s, so 5 s never cleared a
#: ``-D`` drain (tp#2172 C9).
_VETO_PS_TIMEOUT_S = PS_TIMEOUT_SEC
_VETO_PS_RETRIES = 1
# Per-thread veto pass state: nesting depth and whether any read of the pass failed.
_VETO_PASS = threading.local()


@contextmanager
def veto_ps_reads() -> Iterator[None]:
    """Within the block, :func:`_children_map` reads ``ps`` as a veto does (tp#2172 C9).

    Each fresh read gets :data:`_VETO_PS_TIMEOUT_S` and :data:`_VETO_PS_RETRIES` retry, and
    a failed read anywhere in the (outermost) block keeps
    :meth:`ClaudeAdapter.process_scan_failed` true for the rest of it — however long the
    pass runs, a later good read never hides the earlier unknown. Display callers outside
    a block keep the short read. Nests; per thread.
    """
    depth = getattr(_VETO_PASS, "depth", 0)
    if depth == 0:
        _VETO_PASS.failed = False
    _VETO_PASS.depth = depth + 1
    try:
        yield
    finally:
        _VETO_PASS.depth = depth


def _in_veto_pass() -> bool:
    return bool(getattr(_VETO_PASS, "depth", 0))


def _read_ps_children() -> subprocess.CompletedProcess[str] | None:
    """One ``ps`` run (retried once in a veto pass); ``None`` when every attempt failed."""
    veto = _in_veto_pass()
    if not veto:
        # A display read takes the one ``ccc ls`` started at launch (tp#3541), if fresh.
        early = psprefetch.take()
        if early is not None:
            return early
    timeout = _VETO_PS_TIMEOUT_S if veto else _DISPLAY_PS_TIMEOUT_S
    for _attempt in range(1 + (_VETO_PS_RETRIES if veto else 0)):
        try:
            result = subprocess.run(
                list(psprefetch.PS_ARGV),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (subprocess.SubprocessError, OSError):
            continue
        if result.returncode == 0:
            return result
    return None


# A Bash-tool shell signature: Claude Code runs every Bash tool call as a zsh that
# first ``source``s a per-session shell snapshot under ``~/.claude/shell-snapshots/``.
# A *foreground* call keeps the session "busy"; one that survives into an idle session
# is a background task (``run_in_background``). This path substring identifies such a
# shell and excludes the session's persistent helpers (MCP servers, ``caffeinate`` …),
# which are not snapshot shells. See ``has_background_task`` + ``models.derive_status``.
_BG_SHELL_SIGNATURE = "shell-snapshots/snapshot-"

# A keep-warm timer: a ``run_in_background`` Bash task running ``~/.claude/hooks/
# cc-keepwarm.sh`` that only sleeps and re-pings to keep the prompt cache warm. It is
# disposable — killing it loses nothing, and the successor's own keep-warm guard arms its
# own timer; nothing is handed over — so it is never background work that must veto a
# switch. See ``is_keepwarm_command``.
_KEEPWARM_MARKER = "cc-keepwarm.sh"

# A ``claude`` process launched by ``ccc start-job`` (or the user) carries an explicit
# ``--effort <level>`` / ``--effort=<level>`` argument. This parses the level out of the
# live process's command line (see ``session_effort``); the value is validated against
# ``models.EFFORT_LEVELS`` by the caller.
_EFFORT_ARG_RE = re.compile(r"--effort(?:=|\s+)(\S+)")

# Seconds a "no transcript found" resolution is trusted before the glob fallback
# re-runs. A found path is cached indefinitely (transcripts never move) but
# revalidated with a cheap exists() on every hit; the exact-munged-path probe
# still runs on every negative hit, so a brand-new transcript in its canonical
# location is picked up instantly — only cross-account glob DISCOVERY is delayed.
_TRANSCRIPT_NEG_TTL = 60.0
# The persisted id → folder listing of every ``projects/`` dir (``livestatus.transcript_index``
# ``persist=``), under ``config.app_home()``.
_INDEX_FILE = "transcript-index-v1.json"


def _same_dir(a: Path, b: Path) -> bool:
    """True if paths *a* and *b* point at the same directory (resolve-tolerant)."""
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def _resolve_registry_group(entries: list[LiveSession]) -> LiveSession:
    """Collapse every registry entry for ONE session id into the single truthful one.

    A crashed session leaves its ``sessions/<pid>.json`` behind, so the same id can sit
    in several registries (or twice in one) with only ONE running process. Two rules:

    * **A live entry always wins.** A stale dead entry must never shadow the running
      process — that would report ``alive=False``, park a working session and make
      ``focus-job`` refuse. Ties (and all-dead groups) break on ``updated_at``.
    * **A D9 conflict needs two LIVE entries in different accounts.** "Live in two
      accounts" is about running processes, not leftover files: flagging a dead entry
      would blank ``config_dir`` forever (the stale file never "exits"), permanently
      refusing resume for an id that merely once ran under the other account — exactly
      what resuming a session under the second account's ``claude --resume`` produces.

    The choice itself is :func:`livestatus.resolve_registry_group` (shared with the lean
    status line); this applies it: warn on a conflict, flag the row, blank its account.
    Several live entries, in one account or two, make the row ``doubtful``.
    """
    index, conflict = livestatus.resolve_registry_group(
        [(e.alive, e.updated_at, e.config_dir) for e in entries]
    )
    chosen = entries[index]
    if sum(e.alive for e in entries) > 1:
        chosen.doubtful = True
    if conflict is not None:
        # accounts ⇄ adapters cycle keeps this import local
        from .. import accounts  # pylint: disable=import-outside-toplevel

        first, second = conflict
        accounts.warn_conflict(chosen.session_id, first, second)
        chosen.conflict = True
        chosen.config_dir = ""
    return chosen


# Wrapper blocks Claude Code wraps around a user turn that are not part of what the
# human typed: slash-command stubs, the stdout it echoes back, the hook / session
# context appended as <system-reminder>, and the <task-notification> blocks the harness
# injects as a *user* record every time a background agent/task finishes. All are
# stripped before a prompt is shown; a record whose text is *only* such a wrapper (a
# lone task-notification is the common case) then collapses to "" and is skipped, so
# `ccc peek` lists real human prompts only — not background-task completion notices.
_PROMPT_WRAPPER_RE = re.compile(
    r"<(command-[a-z]+|local-command-[a-z]+|system-reminder|bash-[a-z]+|task-notification)>"
    r".*?</\1>",
    re.DOTALL,
)
# In-process caches for the two per-transcript facts, keyed by the file's
# ``(mtime_ns, size)`` identity — the same pin the persisted ``transcript_scan`` row uses
# (see ``store.transcript_scans``), so a cache hit means "this exact file state".
# session_id -> (mtime_ns, size, marker found, bytes scanned)
_CODEX_WORKFLOW_CACHE: dict[str, tuple[int, int, bool, int]] = {}
# transcript path -> (mtime_ns, size, observed model)
_OBSERVED_MODEL_CACHE: dict[str, tuple[int, int, str | None]] = {}


def _prompt_payload_text(content: object) -> str | None:
    """The human-readable text of a prompt payload, or ``None`` if it carries none.

    A prompt is stored either as a plain string or — as soon as the human pasted an
    image alongside it — as a block list, in which case only the ``text`` blocks are
    prose (image blocks are skipped). Both ``user`` records and ``queued_command``
    attachments use these two shapes, so both read them through here.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    return " ".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _user_prompt_text(record: dict) -> str | None:
    """The human-typed text of a transcript record, or ``None`` if it is not one.

    A genuine prompt is a main-chain ``user`` record whose content is a string or a
    block list with real ``text`` — not a ``tool_result``-only list, not meta /
    sidechain bookkeeping. Wrapper blocks (slash-command stubs, echoed command
    stdout, appended ``<system-reminder>`` hook context) are stripped.
    """
    if not isinstance(record, dict) or record.get("type") != "user":
        return None
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, list):
        blocks = [block for block in content if isinstance(block, dict)]
        if blocks and all(block.get("type") == "tool_result" for block in blocks):
            return None  # a tool result fed back to the model, not a prompt
    text = _prompt_payload_text(content)
    if text is None:
        return None
    cleaned = _PROMPT_WRAPPER_RE.sub("", text).strip()
    return cleaned or None


def _queued_prompt_text(record: dict) -> str | None:
    """The human-typed text of a *queued* prompt record, or ``None`` if it is not one.

    A prompt typed while Claude Code is still working is **queued**, and the queue
    drains it into the conversation as an ``attachment`` record of type
    ``queued_command`` — never as a ``user`` record. So :func:`_user_prompt_text`
    alone silently drops every such turn (it was the whole reason a real ask went
    missing from the ``ccc peek`` prompts tab). The record sits at the position where
    the queue delivered it, so reading it in file order keeps the conversation order.

    Two of the three flavours are not human prose and stay excluded: ``commandMode ==
    "task-notification"`` is the harness's background-agent completion notice, and
    ``origin.kind == "peer"`` is a ``<cross-session-message>`` injected by another
    Claude session. A missing ``origin`` is human (older Claude Code wrote none).
    """
    if (
        not isinstance(record, dict)
        or record.get("type") != "attachment"
        or record.get("isMeta")
        or record.get("isSidechain")
    ):
        return None
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    if attachment.get("commandMode") != "prompt":
        return None
    origin = attachment.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    text = _prompt_payload_text(attachment.get("prompt"))
    if text is None:
        return None
    cleaned = _PROMPT_WRAPPER_RE.sub("", text).strip()
    return cleaned or None


HUMAN_PROMPT_SCAN_BYTES = 4 * 1024 * 1024  # how far has_human_prompt reads into a transcript


def has_human_prompt(path: Path, max_bytes: int = HUMAN_PROMPT_SCAN_BYTES) -> bool:
    """True when the transcript at *path* holds a human prompt (tp#2326 D3).

    A prompt is what :func:`_user_prompt_text` or :func:`_queued_prompt_text` classifies
    as one: a missing ``origin`` is human, tool-result-only and ``isMeta`` / sidechain
    records are not prompts. Reads at most the first *max_bytes*, line by line, and
    skips a line that is not JSON. A missing file → ``False``; any other ``OSError``
    propagates (the caller decides what an unreadable transcript means).
    """
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return False
    with handle:
        seen = 0
        for raw in handle:
            seen += len(raw)
            if seen > max_bytes:
                break
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if _user_prompt_text(record) is not None or _queued_prompt_text(record) is not None:
                return True
    return False


_ANSWER_PICKED = "✅"
_ANSWER_UNPICKED = "⬜"


def _split_answer(answer: str, labels: list[str], multi: bool) -> tuple[set[str], str]:
    """``(picked labels, free text)`` of one AskUserQuestion *answer* string.

    Claude Code stores a single-select pick as the bare label and a multi-select one as
    the ticked labels joined by ``", "``; anything that is no label is the text the
    human typed into the "Other" box. A label may itself contain ``", "``, so the
    multi-select split re-joins the longest run of pieces that forms a label.
    """
    if answer in labels:
        return {answer}, ""
    if not multi:
        return set(), answer
    parts = answer.split(", ")
    picked: set[str] = set()
    other: list[str] = []
    i = 0
    while i < len(parts):
        for j in range(len(parts), i, -1):
            candidate = ", ".join(parts[i:j])
            if candidate in labels:
                picked.add(candidate)
                i = j
                break
        else:
            other.append(parts[i])
            i += 1
    return picked, ", ".join(other)


def _format_question(question: dict, answers: dict, annotations: dict) -> str:
    """One answered question: header, question text, every option ✅/⬜, Other + note."""
    text = str(question.get("question", "")).strip()
    header = str(question.get("header", "")).strip()
    multi = bool(question.get("multiSelect"))
    options = [o for o in question.get("options") or [] if isinstance(o, dict)]
    labels = [str(o.get("label", "")) for o in options]
    answer = answers.get(text, answers.get(question.get("question")))
    picked, other = _split_answer(str(answer), labels, multi) if answer is not None else (set(), "")
    title = f"❓ {header or 'Question'}" + (" (multi-select)" if multi else "")
    lines = [title, text]
    for label in labels:
        lines.append(f"  {_ANSWER_PICKED if label in picked else _ANSWER_UNPICKED} {label}")
    if other:
        lines.append(f"  {_ANSWER_PICKED} Other: {other}")
    if answer is None:
        lines.append("  (no answer)")
    note = annotations.get(text) if isinstance(annotations, dict) else None
    notes = note.get("notes") if isinstance(note, dict) else None
    if notes:
        lines.append(f"  📝 {notes}")
    return "\n".join(lines)


def _answer_text(record: dict) -> str | None:
    """The human's AskUserQuestion decision in *record*, rendered, or ``None``.

    Answering the question tool is a human turn just like typing a prompt, but it is
    stored as the ``tool_result`` of the ``AskUserQuestion`` call — a ``user`` record
    whose ``toolUseResult`` carries the ``questions`` (with their options) and the
    ``answers`` keyed by question text. Each question renders with every option marked
    ✅ (picked / ticked) or ⬜, plus any free "Other" text and annotation note.
    """
    if not isinstance(record, dict) or record.get("type") != "user":
        return None
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    result = record.get("toolUseResult")
    if not isinstance(result, dict):
        return None
    questions = result.get("questions")
    answers = result.get("answers")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return None
    annotations = result.get("annotations") or {}
    blocks = [_format_question(q, answers, annotations) for q in questions if isinstance(q, dict)]
    return "\n\n".join(blocks) or None


def _prompt_text(record: dict) -> str | None:
    """The human prompt of *record* — typed at an idle prompt, queued while busy, or an
    AskUserQuestion answer (:func:`_answer_text`).

    The single filter behind every prompt listing (``ccc peek``'s prompts tab, the
    ``(N)`` indexing of its session tab, and the vault session mirrors), so the
    on-disk shapes a human turn can take never diverge between them.
    """
    return _user_prompt_text(record) or _queued_prompt_text(record) or _answer_text(record)


def _tool_result_text(content: object) -> str:
    """Flatten a ``tool_result`` block's ``content`` payload to plain text (else "").

    The payload is a string, or a list of blocks whose ``text`` fields carry the
    output (image/other block types are skipped).
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p)


def _model_in_line(line: bytes) -> str | None:
    """The real ``message.model`` of one raw transcript line, or ``None``.

    The prefilter (the raw bytes ``"assistant"`` AND ``"model"`` both present) is what makes
    the tail read cheap: transcripts are written as COMPACT JSON, so a record that carries a
    model always contains those exact byte sequences and a line that does not can be
    rejected without a ``json.loads``. ``"<synthetic>"`` is the harness's own placeholder
    model and never counts.
    """
    if b'"assistant"' not in line or b'"model"' not in line:
        return None
    try:
        record = json.loads(line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None  # a partial line (live transcript mid-write) or plain junk
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    value = message.get("model")
    return value if isinstance(value, str) and value and value != "<synthetic>" else None


def last_model_in_file(path: Path, chunk_size: int = 65536) -> str | None:
    """The raw ``message.model`` of the LAST real assistant record in transcript *path*.

    Reads the file BACKWARDS in *chunk_size* blocks and returns on the first hit, because
    the answer is essentially always in the last 64 KiB (198 of 200 sampled transcripts):
    the previous forward walk parsed every line of every stored transcript on each pass —
    376k lines across 677 sessions, ~27 s of a cold ``ccc ls``. Each block carries its
    leading partial line into the next (earlier) block, so no record is split by the
    chunking; lines are then examined newest-first (see :func:`_model_in_line`).

    A trailing partial line (a live transcript caught mid-write) simply fails to parse and
    is skipped, as are blank lines. ``None`` when the file is empty or holds no real
    assistant record.

    A read failure RAISES :class:`OSError` — it is not a fact about the transcript, and
    swallowing it as ``None`` would let a transient EIO/EACCES be persisted as "this
    session ran on no model" (see ``scan_transcript`` § Property P). Every caller contains
    it and simply retries on the next pass.
    """
    with path.open("rb") as handle:
        pos = handle.seek(0, os.SEEK_END)
        carry = b""  # partial first line of the block already scanned
        while pos > 0:
            start = max(0, pos - chunk_size)
            handle.seek(start)
            block = handle.read(pos - start) + carry
            pos = start
            lines = block.split(b"\n")
            if pos > 0:  # lines[0] continues into the block before this one
                carry = lines[0]
                lines = lines[1:]
            for line in reversed(lines):
                model = _model_in_line(line)
                if model is not None:
                    return model
    return None


def codex_marker_in_file(path: Path, start: int = 0, chunk_size: int = 1 << 20) -> tuple[bool, int]:
    """Scan bytes ``[start, size)`` of *path* for the Codex-workflow marker.

    Returns ``(found, size)``: the size is the offset the scan covered, so the next pass
    over an append-only transcript can resume there instead of re-reading the whole file
    (a full-file scan of every session cost ~7 s of a cold ``ccc ls``). Consecutive chunks
    overlap by ``len(marker) - 1`` bytes so a marker straddling a boundary is still found,
    and a resume rewinds by the same ``len(marker) - 1`` bytes: a live transcript can be
    caught mid-write, so the pass that recorded *start* may have covered the first half of
    a marker whose second half landed later. The rewound window is one byte too short to
    hold a whole marker, so it can never re-find one that ended at or before *start*.
    A *start* past the end means the file was truncated or rewritten under us, so the scan
    restarts from 0.

    A read failure RAISES :class:`OSError` rather than reporting ``(False, start)``: "I
    could not read it" is not the fact "no marker", and persisting it would freeze a
    wrong answer into the scan row (see ``scan_transcript`` § Property P). Every caller
    contains it and retries on the next pass.
    """
    marker = _CODEX_WORKFLOW_MARKER.encode()
    overlap = len(marker) - 1
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        # Cross-pass split (see the docstring): re-read the last ``overlap`` bytes before
        # *start* — bounded, and never enough to re-find an already-covered marker.
        pos = max(0, start - overlap) if 0 <= start <= size else 0
        handle.seek(pos)
        carry = b""  # tail of the previous chunk, in case the marker straddles
        while pos < size:
            block = handle.read(chunk_size)
            if not block:
                break
            pos += len(block)
            window = carry + block
            if marker in window:
                return True, size
            # Carry the last marker-length-1 bytes of the STREAM (not of this block):
            # correct even when chunk_size is smaller than the marker itself.
            carry = window[-overlap:] if overlap else b""
    return False, size


def first_record_is_queue_op(path: Path) -> bool | None:
    """Whether *path*'s FIRST non-blank record is a ``queue-operation`` — tri-state.

    That first record is the on-disk signature of a headless ``claude -p`` run (the
    prompt is enqueued), whereas an interactive session's transcript opens with session
    meta (``last-prompt`` / ``summary`` / a user message).

    ``True``/``False`` are returned ONLY after the first non-blank line really parsed as
    JSON. ``None`` means "nothing decided yet" — an empty file, an unreadable one, or a
    first record that is not valid JSON (a transcript caught mid-write) — because this
    answer gets PERSISTED (``TranscriptScan.headless``): storing a not-yet-known as
    ``False`` would freeze a headless row into looking interactive forever, so the
    undetermined case must stay distinguishable and be re-probed next pass.
    """
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                record = json.loads(stripped)
                return isinstance(record, dict) and record.get("type") == "queue-operation"
    except (OSError, json.JSONDecodeError):
        return None
    return None  # empty file (or blank lines only): nothing to decide on yet


def events_in_file(path: Path) -> list[SessionEvent]:
    """The normalized conversation events of transcript *path*, oldest first.

    The single schema-aware walk behind the full-session rendering (vault session
    mirrors + the peek panel's session tab — see :mod:`command_center.sessionmd`):

    * ``prompt`` events use the exact :func:`_prompt_text` filter — both the ``user``
      records and the ``queued_command`` attachments a busy-typed prompt lands in — so
      they align 1:1 with :meth:`ClaudeAdapter.all_user_prompts` (same ``(N)``
      indexing as the prompts tab).
    * ``text`` events are main-chain assistant text blocks (thinking is skipped).
    * ``tool`` events are main-chain ``tool_use`` blocks; the later ``tool_result``
      record is paired back onto the event by ``tool_use_id`` (result stays ``None``
      if the transcript ends before the result arrives).

    Meta / sidechain records are skipped throughout. Read errors yield the events
    collected so far (missing file → ``[]``).
    """
    events: list[SessionEvent] = []
    pending: dict[str, SessionEvent] = {}  # tool_use_id → its (unpaired) tool event
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                record = parse_transcript_line(line)
                if record is not None:
                    collect_record_events(record, events, pending)
    except OSError:
        pass
    return events


def parse_transcript_line(line: str) -> object | None:
    """One transcript JSONL line → its decoded record; ``None`` for a blank/malformed line.

    The per-line half of every full-transcript walk (:func:`events_in_file`,
    :meth:`ClaudeAdapter.all_user_prompts_in_file` and the incremental one-pass collector
    in :mod:`command_center.transcript_cache`), so they all skip the same lines.
    """
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def collect_record_events(
    record: object, events: list[SessionEvent], pending: dict[str, SessionEvent]
) -> None:
    """Append one decoded record's events to *events*, pairing tool results via *pending*.

    The per-record half of :func:`events_in_file`: non-dict and sidechain records are
    skipped, everything else goes through :func:`_collect_events`. *pending* maps a
    ``tool_use`` id to its still-unpaired tool event and is the ONLY state carried from
    one record to the next — so feeding records one at a time (the incremental collector)
    yields exactly the events of a whole-file walk. The ``prompt`` events it emits carry
    the same text, in the same order, as :func:`_prompt_text` over the same records.
    """
    if not isinstance(record, dict) or record.get("isSidechain"):
        return
    _collect_events(record, events, pending)


def _collect_events(
    record: dict, events: list[SessionEvent], pending: dict[str, SessionEvent]
) -> None:
    """Append *record*'s events to *events* (helper of :func:`events_in_file`)."""
    rtype = record.get("type")
    if rtype == "attachment":
        # A prompt queued while Claude was busy — the only place it is recorded.
        queued = _queued_prompt_text(record)
        if queued is not None:
            events.append(SessionEvent(kind="prompt", text=queued))
    elif rtype == "user":
        _collect_user_events(record, events, pending)
    elif rtype == "assistant" and not record.get("isMeta"):
        message = record.get("message")
        if isinstance(message, dict):
            _collect_assistant_events(message.get("content"), events, pending)


def _collect_user_events(
    record: dict, events: list[SessionEvent], pending: dict[str, SessionEvent]
) -> None:
    """A user record: the typed prompt and/or the ``tool_result`` blocks answering tools."""
    prompt = _user_prompt_text(record) or _answer_text(record)
    if prompt is not None:
        events.append(SessionEvent(kind="prompt", text=prompt))
    # The same user record may (also) carry tool_result blocks — pair them.
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        event = pending.pop(str(block.get("tool_use_id", "")), None)
        if event is not None:
            event.tool_result = _tool_result_text(block.get("content"))


def _collect_assistant_events(
    content: object, events: list[SessionEvent], pending: dict[str, SessionEvent]
) -> None:
    """An assistant message's text and ``tool_use`` blocks; thinking blocks are skipped."""
    if isinstance(content, str):
        if content.strip():
            events.append(SessionEvent(kind="text", text=content))
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = str(block.get("text", ""))
            if text.strip():
                events.append(SessionEvent(kind="text", text=text))
        elif btype == "tool_use":
            raw_input = block.get("input")
            event = SessionEvent(
                kind="tool",
                tool_name=str(block.get("name", "")),
                tool_input=raw_input if isinstance(raw_input, dict) else {},
            )
            events.append(event)
            block_id = str(block.get("id", ""))
            if block_id:
                pending[block_id] = event
        # thinking / redacted_thinking blocks are deliberately not emitted


def _is_claude_program(command: str) -> bool:
    """True if *command*'s executable (argv[0]) is the ``claude`` CLI itself.

    Matches the program NAME, never a substring of the whole command line: a
    helper whose *path* contains ``.claude`` — the statusline command
    (``bash ~/.claude/statusline-command.sh``) or any hook script under
    ``~/.claude/`` — is NOT a subagent, yet the old ``"claude" in command``
    test counted it, painting an idle session with the green ▶ every refresh.
    Genuine Claude Code subagents run as ``claude -p …`` whose argv[0] basename
    is ``claude`` (whether bare or an absolute path), which this still catches.
    """
    head = command.split(maxsplit=1)
    if not head:
        return False
    return os.path.basename(head[0]) == "claude"


_TRANSCRIPT_TAIL_BYTES = 32 * 1024 * 1024
_TASK_ID_RE = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
# tp#2172 C8: the notification Claude Code sends when an agent STOPS a turn while its own
# background work still runs. The agent is not over: it resumes when that work reports
# back, and the same task id notifies again (the real end is a later notification).
_KEEPALIVE_RE = re.compile(
    rb"stopped with background work of its own still running"
    rb"|is waiting on its own background work"
)
#: How long a kept-alive agent counts as in flight after its last sign of life (the
#: keep-alive notification, its subagent jsonl's mtime); older, it is taken as ended.
KEEPALIVE_STALE_S = 1800


def transcript_turn_in_flight(transcript: Path) -> bool | None:
    """Whether the transcript shows a turn in progress: a tool call awaiting its result, or a
    plain user prompt nothing has answered yet.

    Claude Code stamps the registry ``busy`` the moment a prompt is submitted — BEFORE a
    slash command's inline expansion runs and before the prompt's own record is written —
    so ``busy`` alone cannot tell "a prompt is being expanded" from "a turn is running".
    The transcript can: a turn in flight has an assistant ``tool_use`` with no later
    ``tool_result`` (a tool is executing), or ends on a bare user prompt (the model is
    generating). At expansion time the tail is the PREVIOUS turn's end — assistant text,
    resume attachments, a cancelled prompt's ``<command-name>`` / ``<local-command-*>``
    records — none of which is in flight. ``None`` means unknown (unreadable/unparsable):
    callers treat it as in flight.
    """
    try:
        with transcript.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 256 * 1024))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [line for line in tail.splitlines() if line.strip()]
    if size > 256 * 1024 and lines:
        lines = lines[1:]  # the seek landed mid-record
    pending_tools: set[str] = set()
    last_kind = ""
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            return None
        if not isinstance(record, dict) or record.get("isMeta"):
            continue
        kind = record.get("type")
        content = (record.get("message") or {}).get("content")
        if kind == "assistant":
            last_kind = "assistant"
            pending_tools.update(_blocks(content, "tool_use", "id"))
        elif kind == "user":
            results = _blocks(content, "tool_result", "tool_use_id")
            pending_tools.difference_update(results)
            last_kind = "result" if results else _user_prompt_kind(content)
    # A pending tool, a prompt nobody answered, or a result the model has not continued
    # from: the turn is running. Anything else is the quiet end of the previous one.
    return bool(pending_tools) or last_kind in ("prompt", "result")


def _blocks(content: object, block_type: str, key: str) -> set[str]:
    """The *key* values of every *block_type* block in a message *content* list."""
    if not isinstance(content, list):
        return set()
    return {
        str(block.get(key) or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == block_type
    }


def _user_prompt_kind(content: object) -> str:
    """``"local"`` for a slash-command / local-command record, else ``"prompt"``."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    else:
        text = ""
    return "local" if text.lstrip().startswith(("<command-", "<local-command")) else "prompt"


def is_keepwarm_command(command: str) -> bool:
    """True when *command* runs a keep-warm timer (``_KEEPWARM_MARKER``).

    The ONE predicate both background-work signals use — the transcript side (the
    launching Bash ``tool_use`` command) and the process side (a Bash-tool shell's argv,
    which embeds the command as ``eval '<command>'``). A keep-warm timer is disposable:
    the successor's own keep-warm guard arms its own timer and nothing is handed over, so
    it never vetoes a relaunch.
    """
    return _KEEPWARM_MARKER in command


#: The shells Claude Code's Bash tool runs a call in (``<shell> -c source <snapshot> …``).
_BASH_TOOL_SHELLS = frozenset({"zsh", "bash", "sh"})


def is_bash_tool_shell(command: str) -> bool:
    """True when *command* is POSITIVELY a Claude Code Bash-tool shell's argv.

    Both halves are required: the snapshot path (``_BG_SHELL_SIGNATURE``) AND the
    invocation shape ``<shell> -c source …`` (argv[0] a zsh/bash/sh, argv[1] ``-c``,
    argv[2] ``source``). A process that merely mentions a snapshot path — or a hook that
    happens to run under a shell — is not one.
    """
    if _BG_SHELL_SIGNATURE not in command:
        return False
    words = command.split(maxsplit=3)
    if len(words) < 4 or words[1] != "-c" or words[2] != "source":
        return False
    return words[0].rsplit("/", 1)[-1].lstrip("-") in _BASH_TOOL_SHELLS


def pending_background_work(transcript: Path) -> list[str] | None:
    """Ids of background Bash tasks / agents the session started but was never told finished.

    Keep-warm timers (``is_keepwarm_command``) are left out — the full contract is
    :func:`background_work_split`'s.
    """
    split = background_work_split(transcript)
    return None if split is None else split[0]


def background_work_split(
    transcript: Path, disposable_shell: Callable[[str], bool] | None = None
) -> tuple[list[str], list[str]] | None:
    """``(pending, keepwarm)``: in-flight background task ids, keep-warm timers apart.

    Claude Code does not expose in-process background work anywhere else on disk, but
    the transcript records both ends of it in STRUCTURED fields: a launch is a record
    whose ``toolUseResult`` carries ``backgroundTaskId`` (a ``run_in_background`` Bash
    task) or ``status == "async_launched"`` with an ``agentId`` (a background agent);
    it ends with a ``TaskStop`` tool call that did not error, or with a
    ``<task-notification>`` naming the id in ``<task-id>…</task-id>`` — in ANY of the
    shapes Claude Code has written one (``_notification_task_ids``) — except a keep-alive
    notification (``_KEEPALIVE_RE``: the agent stopped a turn with its own background work
    still running), which keeps it in flight until a later notification / TaskStop, or
    until it shows no sign of life for ``KEEPALIVE_STALE_S`` (tp#2172 C8). Launched minus
    ended = still in flight (order kept). An in-flight Bash task whose launching
    ``tool_use`` command is a keep-warm timer (``is_keepwarm_command``; the launch
    record's ``tool_result.tool_use_id`` names that ``tool_use``) goes to *keepwarm*
    instead of *pending*; agents and every other Bash task count as before.
    *disposable_shell* (close-only, tp#1790; default ``None`` = none) names more
    disposable Bash commands: a task whose launching command satisfies it goes to
    *keepwarm* too (``ccc close -A``: the bound staff agent's doorbell).

    ``None`` means UNKNOWN — the file could not be read, or a record other than the
    (possibly still being written) last line is not JSON — and callers must treat it
    as "refuse", never as "clear". Only the last 32 MB are scanned, which comfortably
    covers any session's background history.
    """
    scan = background_launch_scan(transcript, disposable_shell)
    return None if scan is None else (scan.pending, scan.keepwarm)


@dataclasses.dataclass(frozen=True)
class BackgroundLaunch:
    """A background task's launch record and the ``tool_use`` input that started it."""

    record: dict[str, object]  # the transcript record whose toolUseResult reports the launch
    tool_input: dict[str, object]  # the matching Agent/Task tool_use input ({} when unknown)


@dataclasses.dataclass(frozen=True)
class BackgroundScan:
    """What :func:`background_launch_scan` found: the split plus the launch records."""

    pending: list[str]
    keepwarm: list[str]
    launches: dict[str, BackgroundLaunch]  # every launched task id (ended ones too)


# Tool names whose ``tool_use`` input is kept for the launch map (Bash inputs can be huge
# and the keep-warm check reads them in-pass; agents are what callers need the input of).
_AGENT_TOOL_NAMES = frozenset({"Agent", "Task"})


def background_launch_scan(
    transcript: Path, disposable_shell: Callable[[str], bool] | None = None
) -> BackgroundScan | None:
    """The ONE scan behind :func:`background_work_split` (same contract, same ``None``).

    Reads the last 32 MB (dropping a partial first line), and returns the pending and
    keep-warm ids plus, for every launched task id, its launch record and the Agent/Task
    ``tool_use`` input seen earlier in the same pass. ``None`` means UNKNOWN (unreadable
    file, or a malformed record other than a partial last line).
    """
    try:
        with transcript.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _TRANSCRIPT_TAIL_BYTES))
            raw = handle.read()
    except OSError:
        return None
    lines = raw.split(b"\n")
    if size > _TRANSCRIPT_TAIL_BYTES:
        lines = lines[1:]  # the seek landed mid-record: drop the partial first line
    launched: list[str] = []
    ended: set[str] = set()
    stops: dict[str, str] = {}  # TaskStop tool_use id -> task id it targets
    keepwarm_uses: set[str] = set()  # Bash tool_use ids whose command is a keep-warm timer
    keepwarm: set[str] = set()  # launched task ids that are keep-warm timers
    launches: dict[str, BackgroundLaunch] = {}
    agent_inputs: dict[str, dict[str, object]] = {}  # Agent/Task tool_use id -> input
    kept_alive: dict[str, float] = {}  # task id -> epoch of its keep-alive notification
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if index == len(lines) - 1:
                continue  # a partial last line is the live process mid-write, not corruption
            return None
        if not isinstance(record, dict):
            return None
        task_id = _launched_task_id(record)
        if task_id and task_id not in launched:
            launched.append(task_id)
            use_ids = sorted(_tool_result_use_ids(record) & agent_inputs.keys())
            launches[task_id] = BackgroundLaunch(
                record, agent_inputs[use_ids[0]] if use_ids else {}
            )
        if task_id and keepwarm_uses & _tool_result_use_ids(record):
            keepwarm.add(task_id)
        keepwarm_uses.update(_keepwarm_tool_use_ids(record, disposable_shell))
        agent_inputs.update(_agent_tool_inputs(record))
        notified = _notification_task_ids(record)
        if notified and _KEEPALIVE_RE.search(line):  # last event wins: not over yet
            ended.difference_update(notified)
            kept_alive.update(dict.fromkeys(notified, _record_epoch(record)))
        else:
            ended.update(notified)
        _track_task_stops(record, stops, ended)
    ended.update(_stale_keepalives(transcript, kept_alive, ended))
    in_flight = [task_id for task_id in launched if task_id not in ended]
    return BackgroundScan(
        [task_id for task_id in in_flight if task_id not in keepwarm],
        [task_id for task_id in in_flight if task_id in keepwarm],
        launches,
    )


def _record_epoch(record: dict[str, object]) -> float:
    """*record*'s ISO ``timestamp`` as epoch seconds (``0.0`` when absent or unparseable)."""
    stamp = record.get("timestamp")
    if not isinstance(stamp, str) or not stamp:
        return 0.0
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _stale_keepalives(transcript: Path, kept_alive: dict[str, float], ended: set[str]) -> set[str]:
    """The kept-alive ids (still open in *ended*'s terms) with no sign of life for too long.

    A sign of life is the keep-alive notification itself or a write to the agent's subagent
    jsonl (``<stem>/subagents/agent-<id>.jsonl``); both older than
    :data:`KEEPALIVE_STALE_S` = the agent is taken as ended (tp#2172 C8).
    """
    now = time.time()
    base = transcript.parent / transcript.stem / "subagents"
    stale: set[str] = set()
    for task_id, notified_at in kept_alive.items():
        if task_id in ended:
            continue
        try:
            seen = max(notified_at, (base / f"agent-{task_id}.jsonl").stat().st_mtime)
        except OSError:
            seen = notified_at
        if now - seen > KEEPALIVE_STALE_S:
            stale.add(task_id)
    return stale


def _agent_tool_inputs(record: dict[str, object]) -> dict[str, dict[str, object]]:
    """``tool_use`` id -> input for the Agent/Task ``tool_use`` blocks in *record*."""
    inputs: dict[str, dict[str, object]] = {}
    for block in _content_blocks(record):
        params = block.get("input")
        use_id = block.get("id")
        if (
            block.get("type") == "tool_use"
            and block.get("name") in _AGENT_TOOL_NAMES
            and isinstance(use_id, str)
            and isinstance(params, dict)
        ):
            inputs[use_id] = params
    return inputs


def _content_blocks(record: dict[str, object]) -> list[dict[str, object]]:
    """The dict content blocks of *record*'s ``message`` (``[]`` for any other shape)."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _keepwarm_tool_use_ids(
    record: dict[str, object], disposable_shell: Callable[[str], bool] | None = None
) -> set[str]:
    """Ids of the Bash ``tool_use`` blocks in *record* that launch a keep-warm timer.

    A command *disposable_shell* accepts counts as one too (close-only, tp#1790).
    """
    ids: set[str] = set()
    for block in _content_blocks(record):
        if block.get("type") != "tool_use" or block.get("name") != "Bash":
            continue
        params = block.get("input")
        command = params.get("command") if isinstance(params, dict) else None
        use_id = block.get("id")
        if not (isinstance(command, str) and isinstance(use_id, str)):
            continue
        if is_keepwarm_command(command) or (
            disposable_shell is not None and disposable_shell(command)
        ):
            ids.add(use_id)
    return ids


def _tool_result_use_ids(record: dict[str, object]) -> set[str]:
    """The ``tool_use_id`` of every ``tool_result`` block in *record*."""
    ids: set[str] = set()
    for block in _content_blocks(record):
        use_id = block.get("tool_use_id")
        if block.get("type") == "tool_result" and isinstance(use_id, str):
            ids.add(use_id)
    return ids


def _notification_task_ids(record: dict[str, object]) -> set[str]:
    """Task ids a ``<task-notification>`` carried by *record* reports finished.

    Claude Code has delivered the notice in three record shapes, and a scanner that
    knows only one reports finished work as in flight (28 false "pending" tasks vetoed
    a switch on 2026-09-05): an ``attachment`` record of ``commandMode ==
    "task-notification"`` (its ``prompt``, ≤ 2.0); a ``user`` record whose message
    content IS the notification text — a string or ``text`` blocks (current); and a
    ``queue-operation`` whose ``content`` is one queued while a turn ran (``enqueue``,
    and the ``remove`` that later absorbs it). The task is over the moment any of them
    exists. Free text must START with the ``<task-notification>`` tag so a prompt that
    merely quotes a ``<task-id>`` does not count.
    """
    texts: list[str] = []
    attachment = record.get("attachment")
    if isinstance(attachment, dict) and attachment.get("commandMode") == "task-notification":
        return set(_TASK_ID_RE.findall(str(attachment.get("prompt") or "")))
    kind = record.get("type")
    if kind == "queue-operation":
        texts.append(str(record.get("content") or ""))
    elif kind == "user":
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
    ids: set[str] = set()
    for text in texts:
        if text.lstrip().startswith("<task-notification>"):
            ids.update(_TASK_ID_RE.findall(text))
    return ids


def _launched_task_id(record: dict[str, object]) -> str | None:
    """The id of the background Bash task / agent *record* reports launched, else ``None``."""
    result = record.get("toolUseResult")
    if not isinstance(result, dict):
        return None
    task_id = result.get("backgroundTaskId")
    if not (isinstance(task_id, str) and task_id) and result.get("status") == "async_launched":
        task_id = result.get("agentId")
    return task_id if isinstance(task_id, str) and task_id else None


def _track_task_stops(record: dict[str, object], stops: dict[str, str], ended: set[str]) -> None:
    """Note ``TaskStop`` calls (*stops*: tool_use id → task); successful ones land in *ended*."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name") == "TaskStop":
            params = block.get("input")
            target = params.get("task_id") if isinstance(params, dict) else None
            if isinstance(target, str) and isinstance(block.get("id"), str):
                stops[block["id"]] = target
        elif block.get("type") == "tool_result" and block.get("tool_use_id") in stops:
            if not block.get("is_error"):
                ended.add(stops[block["tool_use_id"]])


def _children_map() -> dict[int, list[tuple[int, str]]]:
    """``{ppid: [(pid, command), …]}`` from one short-lived ``ps`` pass (cached 3 s).

    A ``ps`` that raised, timed out or exited non-zero answers an empty
    :class:`snapshot.PsFailed` (cached like a good read, and its time kept in
    ``_PROC_CACHE["failed_at"]``), so display callers keep degrading on ``{}`` while a
    veto (:meth:`ClaudeAdapter.process_scan_failed`) tells "unknown" from "idle"
    (tp#2172 C8). Inside :func:`veto_ps_reads` the read is the veto's (longer timeout,
    one retry), a failed map — fresh or cached — marks the pass unknown, and a cached
    failure of a short display read is not reused: the veto reads for itself. Only a failed
    veto read sets ``failed_at`` (tp#2172 C9).
    """
    now = time.monotonic()
    veto = _in_veto_pass()
    if isinstance(_PROC_CACHE["ts"], float) and now - _PROC_CACHE["ts"] < 3.0:
        cached: dict[int, list[tuple[int, str]]] = _PROC_CACHE["map"]  # type: ignore[assignment]
        if not (veto and ps_failed(cached) and not _PROC_CACHE.get("veto")):
            if veto and ps_failed(cached):
                _VETO_PASS.failed = True
            return cached
    children: dict[int, list[tuple[int, str]]] = {}
    result = _read_ps_children()
    _PROC_CACHE["veto"] = veto
    if result is None:
        failed: dict[int, list[tuple[int, str]]] = PsFailed()
        _PROC_CACHE["ts"] = time.monotonic()
        _PROC_CACHE["map"] = failed
        if veto:
            _PROC_CACHE["failed_at"] = _PROC_CACHE["ts"]
            _VETO_PASS.failed = True
        return failed
    for line in result.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            child_pid, parent_pid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(parent_pid, []).append((child_pid, parts[2]))
    _PROC_CACHE["ts"] = time.monotonic()
    _PROC_CACHE["map"] = children
    return children


def _command_for_pid(pid: int) -> str | None:
    """The command line of *pid* from the cached process scan (``None`` if not found).

    Reuses the same short-lived ``ps`` snapshot (:func:`_children_map`) that
    ``has_subagent`` / ``has_background_task`` walk, so this costs no extra syscall on a
    refresh that already scanned the tree.
    """
    for entries in _children_map().values():
        for child_pid, command in entries:
            if child_pid == pid:
                return command
    return None


class ClaudeAdapter:  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """Reads Claude Code session state from one or more account config dirs.

    Multi-account (D0/D1/D14): ``discover()`` scans EVERY configured account's
    ``sessions/`` registry and stamps each :class:`LiveSession` with its account's
    absolute ``config_dir``; ``transcript_path`` resolves against the session's own
    account first, then falls back to every other account (so a shared-store symlink
    is an optimisation, never a correctness precondition). The single-home
    constructor (``ClaudeAdapter(claude_home=…)``) still works — a lone home becomes
    ``{"private": home}`` — so every existing call site is unaffected.
    """

    name = "claude"

    def __init__(self, claude_home: Path | None = None) -> None:
        if claude_home is not None:
            self.homes: dict[str, Path] = {"private": Path(claude_home)}
        else:
            self.homes = config.claude_config_dirs()
        # The default account's home backs the back-compat single-home attributes
        # (``self.home`` / ``sessions_dir`` / ``projects_dir``): the passed home, or
        # the account whose dir is ``claude_home()``, else the first configured one.
        default = config.claude_home()
        self.home = next(
            (h for h in self.homes.values() if h == default),
            next(iter(self.homes.values()), default),
        )
        if claude_home is not None:
            self.home = Path(claude_home)
        self.sessions_dir = self.home / "sessions"
        self.projects_dir = self.home / "projects"
        # Per-session-id transcript resolution cache (see ``transcript_path``): a
        # found Path is trusted (revalidated with exists()), a None is trusted for
        # ``_TRANSCRIPT_NEG_TTL`` seconds. Instance-level so a fresh adapter starts clean.
        self._transcript_cache: dict[str, tuple[Path | None, float]] = {}
        # Per-``projects/`` dir id → transcript index (:func:`livestatus.transcript_index`)
        # for the ``*/<id>.jsonl`` fallback, rebuilt once ``_TRANSCRIPT_NEG_TTL`` old.
        self._transcript_index: dict[Path, tuple[dict[str, str], float]] = {}
        # cwd → symlink-resolved cwd for the own-folder probe (:meth:`_resolve_cwd`): a
        # pass resolves thousands of sessions over a few hundred folders. Same TTL.
        self._realpath_cache: dict[str, tuple[str, float]] = {}
        self._prefix_cache: tuple[tuple[Path, ...], tuple[str, ...]] | None = None

    def discover(self) -> list[LiveSession]:
        """Every live session across ALL configured account registries (D0/D9).

        Each entry is stamped with its account's absolute ``config_dir``. An id that is
        RUNNING under two accounts at once is a CONFLICT (D9): warn once, leave
        ``config_dir`` blank and set ``conflict`` so reconcile never mis-attributes it and
        resume/focus refuse until one side exits — never a race won by ``updated_at``.
        """
        groups: dict[str, list[LiveSession]] = {}
        for home in self.homes.values():
            sessions_dir = home / "sessions"
            if not sessions_dir.is_dir():
                continue
            home_str = str(home)
            for path in sessions_dir.glob("*.json"):
                live = self._parse_registry_entry(path, home_str)
                if live is not None:
                    groups.setdefault(live.session_id, []).append(live)
        return [_resolve_registry_group(entries) for entries in groups.values()]

    def registry_dirs(self) -> list[Path]:
        """The ``sessions/`` directories :meth:`discover` reads, one per account home.

        What the TUI's change check stats (see :mod:`refreshgate`) — the cheap proxy for
        "did the live-session registry move", without parsing any entry.
        """
        return [home / "sessions" for home in self.homes.values()]

    def discover_raw(self, session_id: str = "") -> list[LiveSession]:
        """Every live registry entry, UNCOLLAPSED — one per ``sessions/<pid>.json``.

        :meth:`discover` returns one row per session id (``_resolve_registry_group``), which
        is right for display but wrong for a destructive uniqueness check: "is this id live
        under two accounts?" cannot be answered from a list that can only ever hold one row
        per id — the collapsed row merely carries ``conflict=True``, and a caller that takes
        the billing account from its own environment never looks at it (Codex O4). Callers
        that are about to SIGTERM a process use this instead. Filtered to *session_id* when
        given; dead entries are included (the caller decides what ``alive`` must mean).
        """
        out: list[LiveSession] = []
        for home in self.homes.values():
            sessions_dir = home / "sessions"
            if not sessions_dir.is_dir():
                continue
            home_str = str(home)
            for path in sessions_dir.glob("*.json"):
                live = self._parse_registry_entry(path, home_str)
                if live is not None and (not session_id or live.session_id == session_id):
                    out.append(live)
        return out

    def _parse_registry_entry(self, path: Path, home_str: str) -> LiveSession | None:
        """Parse one ``sessions/<pid>.json`` into a stamped :class:`LiveSession`.

        The parse (sdk filter, pid probe) is :func:`livestatus.parse_registry_entry`.
        """
        fields = livestatus.parse_registry_entry(path, home_str, _pid_alive)
        if fields is None:
            return None
        return LiveSession(**fields)

    def _ordered_projects_dirs(self, config_dir: str | None) -> list[Path]:
        """Account ``projects/`` dirs to search, the owning account first (D14)."""
        homes = list(self.homes.values())
        if config_dir:
            try:
                owner = Path(config_dir).expanduser().resolve()
            except OSError:
                owner = Path(config_dir).expanduser()
            homes.sort(key=lambda h: 0 if _same_dir(h, owner) else 1)
        return [home / "projects" for home in homes]

    def transcript_path(
        self, cwd: str, session_id: str, config_dir: str | None = None
    ) -> Path | None:
        """Resolve the JSONL transcript, owning account first, others as fallback (D14).

        Tries each account's ``projects/`` dir in turn — exact munged path, then the
        ``*/<id>.jsonl`` glob — starting with the session's own account (*config_dir*)
        when known. This makes D0's shared-store symlink an optimisation rather than a
        correctness precondition: a transcript resolves even if the trees were never
        shared. ``None`` when no account holds it.

        Resolution is memoized per session id (ids are unique UUIDs, so the found
        transcript is THE session's transcript regardless of cwd spelling or account
        ordering — the cross-account glob is the TUI-refresh hot path). A positive hit
        is revalidated with a cheap ``exists()`` (a deleted transcript triggers full
        re-resolution); a negative result is trusted for ``_TRANSCRIPT_NEG_TTL`` seconds
        with the exact-munged-path probe still live, so a new transcript in its canonical
        location lands instantly — only cross-account glob DISCOVERY is delayed. The
        plain-dict cache is safe under the GIL for the TUI's worker-thread use: a race
        only causes redundant re-resolution, never a wrong answer. The memo-free search
        itself is :func:`livestatus.find_transcript` (shared with the lean status line).

        The ``*/<id>.jsonl`` fallback reads a per-instance id index (:meth:`_index_for`)
        instead of globbing: one listing of every project folder answers every miss of a
        pass (a ``ccc ls`` over thousands of rows used to sweep ~1,800 folders per account
        for EACH session whose transcript is not under its cwd). The index is rebuilt once
        ``_TRANSCRIPT_NEG_TTL`` old, so a transcript that appears outside its cwd's folder
        is discovered within that window, as with the negative memo.
        """
        cached = self._transcript_cache.get(session_id)
        if cached is not None:
            path, stamp = cached
            if path is not None:
                if path.exists():
                    return path
                self._transcript_cache.pop(session_id, None)  # deleted → full re-resolve below
            elif time.monotonic() - stamp < _TRANSCRIPT_NEG_TTL:
                # cheap exact-path probes only; skip the expensive glob during the TTL
                candidate = livestatus.find_transcript(
                    self._ordered_projects_dirs(config_dir),
                    cwd,
                    session_id,
                    glob=False,
                    resolve=self._resolve_cwd,
                )
                if candidate is not None:
                    self._transcript_cache[session_id] = (candidate, time.monotonic())
                return candidate
        resolved = livestatus.find_transcript(
            self._ordered_projects_dirs(config_dir),
            cwd,
            session_id,
            index=self._index_for,
            resolve=self._resolve_cwd,
        )
        self._transcript_cache[session_id] = (resolved, time.monotonic())
        return resolved

    def resume_folders(self, folder: str, config_dir: str | None = None) -> list[str]:
        """The project folders ``claude --resume <id>`` started in *folder* looks in.

        Claude Code reads only *folder*'s own project folder under the account it runs on
        (any account when *config_dir* is unknown), so unlike :meth:`transcript_path` this
        never falls back to another account or project folder. Not memoized: a listing keeps
        the answer per folder (:class:`command_center.resume_target.ResumeTargets`).
        """
        homes = [Path(config_dir).expanduser()] if config_dir else list(self.homes.values())
        return [
            found
            for home in homes
            for found in livestatus.project_folders(home / "projects", folder)
        ]

    def _resolve_cwd(self, cwd: str) -> str:
        """``os.path.realpath(cwd)``, memoized per folder for ``_TRANSCRIPT_NEG_TTL`` seconds.

        The own-folder probe resolves the cwd's symlinks for every session; thousands of
        sessions share a few hundred folders, so each distinct folder is resolved once.
        """
        now = time.monotonic()
        cached = self._realpath_cache.get(cwd)
        if cached is not None and now - cached[1] < _TRANSCRIPT_NEG_TTL:
            return cached[0]
        resolved = os.path.realpath(cwd)
        self._realpath_cache[cwd] = (resolved, now)
        return resolved

    def _projects_prefixes(self) -> tuple[str, ...]:
        """``"<home>/projects/"`` of every account, rebuilt only when :attr:`homes` changes."""
        homes = tuple(self.homes.values())
        cached = self._prefix_cache
        if cached is None or cached[0] != homes:
            cached = self._prefix_cache = (
                homes,
                tuple(f"{home / 'projects'}{os.sep}" for home in homes),
            )
        return cached[1]

    def _stored_transcript(
        self, session_id: str, stored: str
    ) -> tuple[Path, os.stat_result] | None:
        """*stored* (the transcript path a persisted scan pinned) with its ``stat``, when it
        is still a file under one of this adapter's ``projects/`` dirs; else ``None``.

        One ``stat`` instead of a full resolution (cwd symlinks resolved, the own folder
        probed per account, and for a transcript outside its cwd's folder the id index):
        a session id is a unique UUID, so the file a scan found is THE session's transcript
        while it exists. Skipped when this instance already memoized a found path (that one
        is revalidated by :meth:`transcript_path` itself); a hit is memoized like a resolved one.
        """
        if not stored:
            return None
        cached = self._transcript_cache.get(session_id)
        if cached is not None and cached[0] is not None:
            return None
        if not stored.startswith(self._projects_prefixes()):
            return None
        try:
            st = os.stat(stored)  # the plain string: once per session, thousands per pass
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        path = Path(stored)
        self._transcript_cache[session_id] = (path, time.monotonic())
        return path, st

    def _index_for(self, projects_dir: Path) -> dict[str, str]:
        """*projects_dir*'s id → folder index, rebuilt once ``_TRANSCRIPT_NEG_TTL`` old.

        Shared by symlink-resolved dir: accounts whose ``projects/`` trees are one store
        (D0) list it once, not once per account.
        """
        now = time.monotonic()
        cached = self._transcript_index.get(projects_dir)
        if cached is not None and now - cached[1] < _TRANSCRIPT_NEG_TTL:
            return cached[0]
        real = Path(os.path.realpath(projects_dir))
        shared = self._transcript_index.get(real)
        if shared is None or now - shared[1] >= _TRANSCRIPT_NEG_TTL:
            shared = (
                livestatus.transcript_index(real, persist=config.app_home() / _INDEX_FILE),
                now,
            )
            self._transcript_index[real] = shared
        self._transcript_index[projects_dir] = shared
        return shared[0]

    def all_user_prompts_in_file(self, path: Path) -> list[str]:
        """Every human-typed prompt in transcript *path*, oldest first (cleaned).

        Walks the whole file — a prompt can sit far behind a long agentic turn, so
        the tail-only read used for halt detection is not enough here. Applies the
        same :func:`_prompt_text` filter as the last-prompt case (meta / sidechain /
        tool-result records are skipped, wrappers stripped), so a prompt typed while
        Claude was busy — queued, and stored as a ``queued_command`` attachment rather
        than a ``user`` record — is listed too. Cheap in practice: run on demand for
        ``ccc peek``, not per refresh.
        """
        prompts: list[str] = []
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    record = parse_transcript_line(line)
                    if not isinstance(record, dict):
                        continue  # blank / malformed / non-object: never a prompt
                    text = _prompt_text(record)
                    if text is not None:
                        prompts.append(text)
        except OSError:
            return prompts
        return prompts

    def last_prompt_in_file(self, path: Path) -> str | None:
        """The last human-typed prompt in transcript *path* (cleaned), or ``None``."""
        prompts = self.all_user_prompts_in_file(path)
        return prompts[-1] if prompts else None

    def all_user_prompts(self, cwd: str, session_id: str) -> list[str]:
        """Every prompt the human typed in *session_id*, oldest first (for ``ccc peek``).

        ``[]`` when the transcript is missing or holds no human turn yet.
        """
        path = self.transcript_path(cwd, session_id)
        return self.all_user_prompts_in_file(path) if path is not None else []

    def session_events(self, cwd: str, session_id: str) -> list[SessionEvent]:
        """The session's normalized conversation events (see :func:`events_in_file`).

        ``[]`` when the transcript is missing. Callers cache by transcript mtime
        (see ``sessionmd``) — this always re-reads.
        """
        path = self.transcript_path(cwd, session_id)
        return events_in_file(path) if path is not None else []

    def uses_codex_workflow(self, cwd: str, session_id: str) -> bool:
        """True if this transcript invoked the Codex implementation workflow.

        The launch ``job_type`` covers future jobs started through ccc; this catches manual
        use of the slash command or same-named skill by scanning the transcript for the
        workflow marker (:func:`codex_marker_in_file`). The in-process cache is keyed by the
        file's ``(mtime_ns, size)`` identity: an unchanged file answers from the cache, a
        GROWN one is scanned only over the bytes appended since the last pass (transcripts
        are append-only), and any other change (a rewrite in place) forces a full rescan.
        A marker once seen is sticky — it can never un-happen.

        This is the per-process view; :meth:`scan_transcript` is the same answer persisted
        across processes (``store.transcript_scans``).
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return False
        try:
            st = path.stat()
        except OSError:
            return False
        start = 0
        cached = _CODEX_WORKFLOW_CACHE.get(session_id)
        if cached is not None:
            c_mtime, c_size, c_found, c_scanned = cached
            if c_found:
                return True
            if c_mtime == st.st_mtime_ns and c_size == st.st_size:
                return False
            if st.st_size > c_size:  # grew → only the new bytes can hold a new marker
                start = c_scanned
        found, scanned_to = codex_marker_in_file(path, start)
        _CODEX_WORKFLOW_CACHE[session_id] = (st.st_mtime_ns, st.st_size, found, scanned_to)
        return found

    def observed_model(self, cwd: str, session_id: str) -> str | None:
        """The model the session actually ran on — its last real ``message.model``.

        Returns the ``message.model`` value of the LAST assistant record in the
        transcript, skipping any whose model is missing or the harness-injected literal
        ``"<synthetic>"``. This is the OBSERVED model, unlike the job-config
        ``llm_overseer``/``llm_exec`` fields (pure DB defaults for a session that was
        never launched as a ccc job). ``None`` when the transcript is missing or holds
        no real model entry.

        The read is a backwards tail scan (:func:`last_model_in_file`), cached in-process
        per transcript path by the file's ``(mtime_ns, size)`` identity — the same pin
        :meth:`scan_transcript` persists across processes.
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        key = str(path)
        cached = _OBSERVED_MODEL_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        model = last_model_in_file(path)
        _OBSERVED_MODEL_CACHE[key] = (st.st_mtime_ns, st.st_size, model)
        return model

    def scan_transcript(
        self, cwd: str, session_id: str, prior: TranscriptScan | None
    ) -> TranscriptScan | None:
        """The session's transcript facts, reusing *prior* when the file is untouched.

        The cross-process counterpart of :meth:`observed_model` + :meth:`uses_codex_workflow`
        (the persisted rows come from ``store.transcript_scans``): one ``stat()`` decides
        whether the file has to be opened at all. When *prior* pins the same
        ``(path, mtime_ns, size)`` the very SAME object is returned, so a caller can test
        ``new is prior`` to know there is nothing to re-persist — that identity is what makes
        a pass over hundreds of frozen (done/parked) transcripts cost one stat each instead
        of a full re-parse.

        Otherwise the model is re-read from the tail and the marker scan resumes at
        ``prior.codex_scanned_to`` — the file is append-only, so only the bytes added since
        the last pass can hold a new marker; a file that shrank below that offset (truncated
        or rewritten) is scanned from 0 again. A marker already found is sticky and is never
        looked for again. ``None`` when no transcript resolves under any account, or it
        cannot be stat'ed.

        ``headless`` (the first record being a queue-operation) is the one fact that can be
        *missing* from an otherwise-current row: rows written before the column existed
        carry ``None``. So an identity match with ``headless is None`` still probes the
        first record once — and only then, when something was actually learned, returns a
        NEW object so the caller persists it. An undetermined probe returns *prior*
        unchanged, which is what keeps a broken/empty transcript from re-writing its row on
        every pass. On a fresh row the fact is carried forward from *prior* ONLY on a
        same-path GROW (an append-only file's first record cannot change); truncation, a
        same-size rewrite or a path change all re-probe.

        **Property P (why no writer needs to win a race).** Every persisted row satisfies
        ``codex_scanned_to <= size``: ``codex_marker_in_file`` reports the size IT saw at
        its own open, which can exceed the ``stat()`` taken a moment earlier on a live
        transcript, so the offset is clamped to the pinned size (bytes covered beyond it
        are simply re-read next pass — bounded). On ANY identity mismatch the next pass
        re-derives every fact from the CURRENT file: the model from the tail, the marker
        from the persisted offset when the file grew else from 0, ``headless`` per the grow
        rule above. So whichever of two concurrent scanners wrote last, the next pass scans
        a superset of the bytes that could hold an unseen marker — a stale write costs one
        bounded re-read, never a wrong sticky fact (``codex=True`` is sticky and an
        append-only file re-finds its marker anyway). This is precisely why
        ``Store.put_transcript_scans`` carries no ordering guard: an
        ``excluded.mtime_ns >= mtime_ns`` rule would refuse *forever* to persist a
        transcript restored with an OLDER mtime, and rescan it on every pass instead.

        A read failure (``OSError`` out of ``last_model_in_file`` /
        ``codex_marker_in_file``) PROPAGATES: it is not a fact about the transcript, so
        nothing is persisted and the caller retries next pass. Only this method's own
        ``stat()`` failure returns ``None`` ("no transcript").

        The file is located from *prior* first: the path a persisted scan pinned, still a
        file under an account's ``projects/`` dir, IS the transcript (one ``stat``, see
        :meth:`_stored_transcript`); only a session without one goes through
        :meth:`transcript_path`.
        """
        hit = self._stored_transcript(session_id, prior.path) if prior is not None else None
        if hit is not None:
            path, st = hit
        else:
            resolved = self.transcript_path(cwd, session_id)
            if resolved is None:
                return None
            try:
                st = resolved.stat()
            except OSError:
                return None
            path = resolved
        same: TranscriptScan | None = None
        if prior is not None and prior.path == str(path):
            if prior.mtime_ns == st.st_mtime_ns and prior.size == st.st_size:
                if prior.headless is not None:
                    return prior  # identity == "nothing changed" (see the docstring)
                # Current row, but from before ``headless`` existed: fill it in once.
                probe = first_record_is_queue_op(path)
                if probe is None:
                    return prior  # nothing learned → no write this pass
                return dataclasses.replace(prior, headless=probe)
            same = prior
        if same is not None and same.codex:
            found, scanned_to = True, st.st_size
        else:
            # Resume only when the file GREW (append-only): any other change — a rewrite in
            # place, same size or smaller — rescans from 0, matching uses_codex_workflow.
            start = same.codex_scanned_to if same is not None and st.st_size > same.size else 0
            found, scanned_to = codex_marker_in_file(path, start)
        # Property P: pin the offset to the size THIS row records, never the (possibly
        # larger) size the marker scan saw at its own open.
        scanned_to = min(scanned_to, st.st_size)
        # The first record of an append-only file cannot change, so a same-path GROW
        # carries the known fact forward; anything else (truncation, a same-size rewrite,
        # a new path) re-reads it.
        headless = (
            same.headless
            if (same is not None and same.headless is not None and st.st_size > same.size)
            else first_record_is_queue_op(path)
        )
        return TranscriptScan(
            session_id=session_id,
            path=str(path),
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            model=last_model_in_file(path),
            codex=found,
            codex_scanned_to=scanned_to,
            scanned_at=now_ms(),
            headless=headless,
        )

    def last_user_prompt(self, cwd: str, session_id: str) -> str | None:
        """The most recent prompt the human typed in *session_id*, cleaned for display.

        ``None`` when the transcript is missing or holds no human turn yet.
        """
        path = self.transcript_path(cwd, session_id)
        return self.last_prompt_in_file(path) if path is not None else None

    def is_oneshot_headless(self, cwd: str, session_id: str) -> bool:
        """True if the transcript opens with a queued one-shot prompt.

        That is the on-disk signature of a headless ``claude -p`` run (e.g.
        ``ai.py``'s commit-message generation): the prompt is enqueued as the very
        first transcript record (``type == "queue-operation"``), whereas an
        interactive session's transcript opens with session meta (``last-prompt`` /
        ``summary`` / a user message). The live ``discover()`` filter already blocks
        new headless rows by entrypoint; this lets ``prune`` retro-detect ones that
        leaked in before the hook learned to skip the ``sdk`` entrypoint, since their
        ``entrypoint`` is no longer on disk once parked.

        The probe itself is :func:`first_record_is_queue_op` (shared with the persisted
        ``TranscriptScan.headless`` fact); its tri-state ``None`` ("not determined yet")
        collapses to ``False`` here — this per-call answer is never stored, and a
        missing/unreadable transcript must not be pruned as headless junk.
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return False
        return first_record_is_queue_op(path) is True

    def claude_version(self, cwd: str, session_id: str) -> str | None:
        """The Claude Code version that last wrote to the session's transcript.

        Every transcript record carries a ``"version"`` field (e.g. ``"2.1.193"``);
        we return the most recent one. Tail-only read, so it stays cheap to poll each
        refresh. ``None`` when the transcript is missing or has no versioned record.
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return None
        for record in reversed(self._tail_records(path)):  # _tail_records is most-recent-last
            version = record.get("version")
            if isinstance(version, str) and version:
                return version
        return None

    def _tail_records(self, path: Path, max_bytes: int = _HALT_TAIL_BYTES) -> list[dict]:
        """Parse the JSONL records in the last *max_bytes* of *path* (most recent last).

        Reads only the tail so a multi-MB transcript stays cheap to poll each refresh.
        When the file exceeds *max_bytes* the first (possibly mid-record) line is dropped.
        Delegates to :func:`livestatus.tail_records`.
        """
        return livestatus.tail_records(path, max_bytes)

    def halt_record(
        self, cwd: str, session_id: str, config_dir: str = "", path: Path | None = None
    ) -> dict | None:
        """The last main-chain assistant record when it is a rate-limit halt, else ``None``.

        The evidence :meth:`is_halted` reduces to a bool, returned whole so a caller can
        take the halt's IDENTITY from it (``uuid``, ``timestamp``) instead of re-deciding
        "is this session halted?" later, when the answer no longer says WHICH account or
        WHICH halt it was (see limitswitch.py). *path* short-circuits resolution for a
        caller that already has the transcript (the ``StopFailure`` hook payload carries
        it); everything else is :meth:`is_halted`'s own scan, unchanged.
        """
        target = path if path is not None else self.transcript_path(cwd, session_id, config_dir)
        if target is None:
            return None
        return livestatus.halt_record(self._tail_records(target))

    def is_halted(self, cwd: str, session_id: str) -> bool:
        """True if the session's last main-chain *assistant* turn is a rate-limit halt.

        The halt's on-disk signature is an ``assistant`` record with
        ``isApiErrorMessage == true`` whose text reads "You've hit your … limit ·"
        (5-hour or weekly window). We look at the last **assistant** record only —
        NOT the last user/assistant record. A trailing *user* record after the error
        (a queued "continue", a background ``<task-notification>``, a slash command,
        or the auto-retry re-attempting the turn) does **not** mean the limit lifted:
        the session is still rate-limited and the next attempt simply 429s again. The
        halt is over only once a *successful* assistant turn follows (one without the
        ``isApiErrorMessage`` flag). Keying on the last user/assistant record instead
        made the status flip-flop HALTED↔WORKING during a wait, because every such
        trailing user record momentarily cleared the halt while the session sat idle
        (still alive, still reporting "busy"), falling through to WORKING (green ▶).
        Sub-agent (``isSidechain``) chatter is ignored — only the main thread counts.
        Gating on ``isApiErrorMessage`` is what keeps the many user prompts and
        task-notifications that merely *quote* the phrase from false-triggering.
        The scan is :func:`livestatus.halt_record` (shared with the lean status line).
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return False
        return livestatus.halt_record(self._tail_records(path)) is not None

    def successful_response_since(self, cwd: str, session_id: str, byte_offset: int) -> bool:
        """True iff a successful MAIN-CHAIN assistant record landed after *byte_offset*.

        "Successful" = a ``type == "assistant"`` record with ``isApiErrorMessage``
        falsy — ANY such record proves the resumed session produced real model output
        (NOT turn completion: one turn can hold many assistant records). Sidechain
        records and ALL API-error records (rate-limit, overloaded, auth, …) never
        count, so a resume whose only yield is the injected prompt + an error turn
        stays "barren". Seeks to *byte_offset* (the transcript size at resume
        dispatch): the byte before it tells whether we sit on a record boundary; a
        partial first line is skipped, JSON-decode errors on a possibly-partial tail
        are ignored, and a file shorter than the offset (truncation/rotation) is a
        conservative False. Called once per observed re-halt, never per poll.
        """
        path = self.transcript_path(cwd, session_id)
        if path is None or byte_offset < 0:
            return False
        try:
            with path.open("rb") as handle:
                if byte_offset > 0:
                    handle.seek(byte_offset - 1)
                    at_boundary = handle.read(1) == b"\n"
                else:
                    at_boundary = True
                data = handle.read()
        except OSError:
            return False
        if not data:
            return False
        lines = data.decode("utf-8", errors="replace").splitlines()
        if not at_boundary and lines:
            lines = lines[1:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or record.get("isSidechain"):
                continue
            if record.get("type") == "assistant" and not record.get("isApiErrorMessage"):
                return True
        return False

    def halt_reset_at_ms(self, cwd: str, session_id: str) -> int:
        """Epoch ms the halting limit says it resets — 0 when absent/unparseable.

        Reads the same last main-chain assistant error record :meth:`is_halted` keys
        on and parses its reset phrasing ("resets 7:20pm", "resets in 2h 7m", ISO,
        epoch) via :func:`session_continue.parse_limit_message`. The session's OWN
        error names the true gate — e.g. a weekly Opus cap that the haiku
        ``--wait-only`` probe cannot see — so auto-resume can back off until then
        instead of relaunching into it every window.
        """
        path = self.transcript_path(cwd, session_id)
        if path is None:
            return 0
        last_assistant: dict | None = None
        for record in self._tail_records(path):
            if record.get("isSidechain"):
                continue
            if record.get("type") == "assistant":
                last_assistant = record
        if last_assistant is None or not last_assistant.get("isApiErrorMessage"):
            return 0
        target = parse_limit_message(_assistant_text(last_assistant), datetime.now())
        if target is None:
            return 0
        try:
            return int(target.timestamp() * 1000)
        except (OverflowError, OSError, ValueError):
            return 0

    def last_activity_ms(self, live: LiveSession) -> int:
        transcript = self.transcript_path(live.cwd, live.session_id)
        if transcript is not None:
            try:
                return int(transcript.stat().st_mtime * 1000)
            except OSError:
                pass
        return live.updated_at or live.status_updated_at or live.started_at

    def process_scan_failed(self) -> bool:
        """True when the process table could not be read (``ps`` failed or timed out).

        Then :meth:`has_subagent` / :meth:`has_background_task` saw an empty tree and
        answered ``False`` — unknown, not idle; the relaunch veto refuses on it (tp#2172 C8).
        A failure within the last ``_PS_FAILURE_WINDOW_S`` counts too, so a pass whose
        earlier read failed is not cleared by a later good one; inside
        :func:`veto_ps_reads`, any failed read of the pass counts (tp#2172 C9).
        """
        if ps_failed(_children_map()):
            return True
        if _in_veto_pass() and getattr(_VETO_PASS, "failed", False):
            return True
        failed_at = _PROC_CACHE.get("failed_at")
        return isinstance(failed_at, float) and (
            time.monotonic() - failed_at < _PS_FAILURE_WINDOW_S
        )

    def has_subagent(self, pid: int, ignore: frozenset[int] = frozenset()) -> bool:
        """Best-effort: True if *pid* has a descendant ``claude`` process (a subagent).

        Claude Code does not expose subagents on disk, so this looks for a live
        child ``claude`` process (e.g. a ``claude -p`` subagent) in the process
        tree. It will not detect in-process Task agents. Pids in *ignore* (and their
        subtrees) are skipped — a caller running INSIDE the session passes its own
        ancestry so the shell it was typed into never counts as background work.
        """
        return self._descendant_matches(pid, _is_claude_program, ignore)

    def has_background_task(
        self,
        pid: int,
        ignore: frozenset[int] = frozenset(),
        *,
        skip_keepwarm: bool = False,
        disposable_shell: Callable[[str], bool] | None = None,
    ) -> bool:
        """Best-effort: True if *pid* has a live descendant Bash-tool shell.

        See ``_BG_SHELL_SIGNATURE``. Walks the same cached process tree as
        :meth:`has_subagent`. Combined with an *idle* raw status (see
        ``models.derive_status``) a match means the session spawned a background task
        that is still running. Deterministic and stateless — recomputed from the live
        process tree each refresh, so it clears the instant the task exits. *ignore*
        as in :meth:`has_subagent` (a ``!``-prefixed command's own Bash-tool shell
        carries the signature too, and must not veto itself).

        *skip_keepwarm* leaves out a shell whose argv runs a keep-warm timer
        (``is_keepwarm_command`` — the Bash tool embeds the command in the shell's argv as
        ``eval '<command>'``); the switch-account veto passes it, the status display does
        not (an idle session holding only a keep-warm timer still reads SNOOZED).
        *disposable_shell* (close-only, tp#1790; default ``None``) leaves out a shell whose
        embedded command (``inflight.shell_command_from_argv``) it accepts; a shell whose
        command cannot be read is never left out.
        """

        def matches(cmd: str) -> bool:
            if _BG_SHELL_SIGNATURE not in cmd:
                return False
            if skip_keepwarm and is_keepwarm_command(cmd):
                return False
            if disposable_shell is not None:
                from ..inflight import shell_command_from_argv

                shell = shell_command_from_argv(cmd)
                return not (shell is not None and disposable_shell(shell))
            return True

        return self._descendant_matches(pid, matches, ignore)

    @staticmethod
    def _descendant_matches(
        pid: int, matches: Callable[[str], bool], ignore: frozenset[int]
    ) -> bool:
        """True when any descendant of *pid* (skipping *ignore* subtrees) satisfies *matches*."""
        if pid <= 0:
            return False
        children = _children_map()
        seen: set[int] = set(ignore)
        stack = [pid]
        while stack:
            parent = stack.pop()
            for child_pid, command in children.get(parent, []):
                if child_pid in seen:
                    continue
                seen.add(child_pid)
                if matches(command):
                    return True
                stack.append(child_pid)
        return False

    def session_effort(self, pid: int) -> str | None:
        """The ``--effort <level>`` the LIVE ``claude`` process *pid* was launched with.

        Reads *pid*'s command line from the same cached ``ps`` scan
        ``has_subagent``/``has_background_task`` use (:func:`_command_for_pid`) and parses a
        ``--effort <level>`` / ``--effort=<level>`` argument, validated against
        :data:`command_center.models.EFFORT_LEVELS`. ``None`` when the process is gone, the
        flag is absent, or its value is not a known level. Like :meth:`observed_model` this
        is NOT part of the ``Adapter`` protocol — callers getattr-probe it defensively.
        """
        if pid <= 0:
            return None
        command = _command_for_pid(pid)
        if not command:
            return None
        match = _EFFORT_ARG_RE.search(command)
        if match is None:
            return None
        level = match.group(1)
        return level if level in EFFORT_LEVELS else None

    def todos(self, session_id: str, config_dir: str | None = None) -> list[tuple[str, str]]:
        """Claude Code's in-session TodoWrite list as ``[(status, subject)]``.

        Stored at ``<account>/tasks/<session-id>/<n>.json``. *config_dir* selects the
        account's ``tasks/`` dir (the default account's when ``None``); an account that
        never wrote a task list (e.g. ``~/.claude-work/tasks`` may not exist yet) simply
        yields ``[]``. Empty unless the agent actually used the TodoWrite tool this turn.
        """
        base = Path(config_dir).expanduser() if config_dir else self.home
        task_dir = base / "tasks" / session_id
        if not task_dir.is_dir():
            return []
        files = list(task_dir.glob("*.json"))
        files.sort(key=lambda p: int(p.stem) if p.stem.isdigit() else 1_000_000)
        todos: list[tuple[str, str]] = []
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            subject = data.get("subject") or data.get("content") or ""
            if subject:
                todos.append((str(data.get("status", "pending")), str(subject)))
        return todos

    def probe(self) -> bool:
        if not self.sessions_dir.is_dir():
            return False
        for path in self.sessions_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if "sessionId" in data and "pid" in data:
                return True
        return False
