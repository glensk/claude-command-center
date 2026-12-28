"""Claude Code transcript reader for the voice bridge (``ccc inspect/send/answer/delivery``).

The second module of the adapter package that knows Claude Code's undocumented JSONL
schema (``adapters/claude.py`` is the first): everything the bridge needs from a
transcript is derived here, so a schema change breaks at most this package.

Facts it relies on (Claude Code 2.1.29x, verified by the S-INSPECT fixtures in
``tests/fixtures/inspect/``):

- one record per content block; the blocks of one API message share ``message.id``;
- a turn ends with an assistant ``stop_reason`` of ``end_turn`` (or ``stop_sequence`` /
  ``max_tokens``) followed by ``system/stop_hook_summary`` + ``system/turn_duration``;
- a prompt typed at an idle prompt is a ``user`` record; one typed while busy is first a
  ``queue-operation/enqueue`` record (``content``, no uuid), later either ``remove`` +
  ``attachment/queued_command`` (absorbed mid-turn) or ``dequeue`` + a plain ``user``
  record; background-task notices are enqueues too (``<task-notification>`` prefix);
- a pending ``AskUserQuestion`` is not always the last record (queue-operations and
  attachments may follow it); its answer is the call's ``tool_result`` with top-level
  ``toolUseResult.answers`` keyed by the full question text (multi-select: labels joined
  by ``", "`` in tick order). The tool_result TEXT has two templates — never parse it.

``inspect_records`` is the port of the Phase-0 reference parser; its output for the four
fixtures is pinned by ``tests/test_inspect_decision.py``.
"""

# pylint: disable=too-many-lines  # one schema reader for the whole bridge, by design

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import livestatus

LAST_REPLY_MAX = 1500
LAST_PROMPT_MAX = 500
SUMMARY_MAX = 800

INTERRUPT_MARKERS = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
END_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "max_tokens"})
END_SYSTEM_SUBTYPES = frozenset({"stop_hook_summary", "turn_duration"})
TASK_NOTIFICATION_PREFIX = "<task-notification>"
ASK_TOOL = "AskUserQuestion"

# Heading and `You` lines may be wrapped in one backtick pair (inline-code color, 2026-10-29).
TODO_HEADING_RE = re.compile(r"^\s*#{1,6}\s*`?To-do list`?\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^\s*#{1,6}\s")
#: A ``You [decision]:`` line: the same prefixes as :data:`TODO_ACTION_RE` (optional
#: ``N.``/``N)`` number, optional ``-``/``*`` bullet, optional backticks), so bare,
#: bulleted and numbered decision lines all count.
TODO_DECISION_RE = re.compile(r"^\s*(?:\d+[.)]\s*)?(?:[-*]\s*)?`?You \[decision\]:\s*(.+?)`?\s*$")
OPTION_MARKER_RE = re.compile(r"(?:(?<=\s)|^)([a-z])\)\s+")
RECOMMENDED_RE = re.compile(r"\s*\(recommended\)", re.IGNORECASE)
#: A numbered option marker ``(N)`` / ``(N, recommended)`` that ends an option label.
NUM_OPTION_MARKER_RE = re.compile(r"\s*\((?P<n>\d+)(?P<rec>\s*,\s*recommended)?\)", re.IGNORECASE)
#: The ``,`` / ``, or`` / ``or`` that joins one marked option to the next.
OPTION_JOIN_RE = re.compile(r"^\s*,?\s*(?:or\s+)?", re.IGNORECASE)
CONSEQUENCE_SPLIT_RE = re.compile(r"\s+(?:—|–|--?)\s+")
RECOMMEND_SENTENCE_RE = re.compile(
    r"(?:^|(?<=[.?!])\s+)"
    r"(?:I(?:'d| would)? recommend|My (?:suggestion|recommendation)(?: is)?:?)\s+"
    r"(?P<rec>.+?)(?:\s+because\s+(?P<why>.+?))?[.!]?\s*$",
    re.IGNORECASE,
)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
HEADING_LEVEL_RE = re.compile(r"^\s*(#{1,6})\s")
#: Every ``You [kind]: text`` line of a to-do list (numbered, bulleted or bare).
TODO_ACTION_RE = re.compile(
    r"^\s*(?:\d+[.)]\s*)?(?:[-*]\s*)?`?You\s*\[(?P<kind>[^\]]+)\]"
    r"(?P<rest>[^:]*):\s*(?P<text>.+?)`?\s*$"
)
#: The ``(brief D<n>)`` reference that ends a ``You [decision]`` line (Decision brief
#: convention); the ``D<n>`` names an entry of the ``## Decision briefs`` section.
BRIEF_REF_RE = re.compile(r"\s*\(brief\s+(?P<ref>D\d+)\)\s*[.;,]?\s*$", re.IGNORECASE)
#: A line's tail with the brief AND a question id: ``(brief D1) (tp#12/Q3)``,
#: ``(brief D1, tp#12/Q3)``, ``(tp#12/Q3, brief D1)``. Only read, never cut: consumers key on
#: the text and find the question id in it.
_QUESTION_ID = r"(?:\w+#\w+|script:[\w-]+)/Q\d+"
_TAIL_SEP = r"(?:\s*[,;]\s*|\s+|\s*\)\s*[,;]?\s*\(\s*)"
BRIEF_TAIL_RE = re.compile(
    rf"\((?P<first>{_QUESTION_ID}{_TAIL_SEP})?brief\s+(?P<ref>D\d+)"
    rf"(?(first)|{_TAIL_SEP}{_QUESTION_ID})\)\s*[.;,]?\s*$",
    re.IGNORECASE,
)
TP_ID_RE = re.compile(r"\btp#(\d+)\b")
#: The line that opens a ``**Decision brief**`` block (before an AskUserQuestion call or
#: as a free block of a reply), bare or titled: ``**Decision brief (Q1: cache)**``.
DECISION_BRIEF_HEAD_RE = re.compile(
    r"^\s*\*\*Decision brief(?:\s*\((?P<title>[^*]*)\))?\*\*\s*:?\s*$", re.IGNORECASE
)
#: The ``Q<n>`` / ``D<n>`` of a titled brief head: pairs it with the n-th decision line.
BRIEF_TITLE_NUM_RE = re.compile(r"\b[QD](\d+)\b", re.IGNORECASE)
DECISION_BRIEFS_HEADING_RE = re.compile(r"^\s*#{1,6}\s*Decision briefs\s*$", re.IGNORECASE)
#: One entry of the ``## Decision briefs`` section: ``**D<n> <short title>**``.
BRIEF_ENTRY_RE = re.compile(r"^\s*\*\*(?P<ref>D\d+)\b[^*]*\*\*")
#: A labelled line of a brief (``Background:``, ``Building:``, ``Fit:``, ``Recommendation:``,
#: ``Why now:``, ``Undo:``, ``Checked:``).
BRIEF_LABEL_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?"
    r"(?:Background|Building|Fit|Recommendation|Why now|Undo|Checked)(?:\*\*)?\s*:",
    re.IGNORECASE,
)
BOLD_TITLE_RE = re.compile(r"^\s*\*\*[^*]+\*\*\s*$")
#: Max length of one ``brief`` (head kept — a brief is read from the top).
BRIEF_MAX = 4000


class TranscriptUnknown(ValueError):
    """The transcript does not parse as the schema this module knows."""


# --------------------------------------------------------------------------- records


@dataclass(frozen=True)
class Located:
    """One parsed record and its byte span in the file (``start`` inclusive, ``end`` excl.)."""

    start: int
    end: int
    record: dict[str, Any]


def _parse_lines(data: bytes, base: int, *, strict: bool) -> list[Located]:
    """Every complete JSON-object line of *data* (file offset *base*).

    A last line without its newline is a record still being written and is skipped. A
    malformed COMPLETE line raises :class:`TranscriptUnknown` when *strict*, else is
    skipped (the correlation scanners only look for the shapes they know).
    """
    out: list[Located] = []
    pos = 0
    while pos < len(data):
        nl = data.find(b"\n", pos)
        if nl == -1:
            break  # torn tail: not a complete record yet
        line = data[pos:nl]
        start, pos = base + pos, nl + 1
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if strict:
                raise TranscriptUnknown(f"byte {start}: not JSON") from exc
            continue
        if not isinstance(record, dict):
            if strict:
                raise TranscriptUnknown(f"byte {start}: not an object")
            continue
        out.append(Located(start, base + nl + 1, record))
    return out


def load_records(path: Path) -> list[dict[str, Any]]:
    """Every record of *path*; raises :class:`TranscriptUnknown` on a malformed line.

    A torn last line (no trailing newline: Claude Code is mid-write) is ignored, so a
    live transcript never reads as malformed. ``OSError`` propagates.
    """
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        # A complete file always ends with a newline; a final fragment that already
        # parses is a whole record whose newline has not landed yet — keep it.
        tail_start = data.rfind(b"\n") + 1
        try:
            json.loads(data[tail_start:])
            data += b"\n"
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return [loc.record for loc in _parse_lines(data, 0, strict=True)]


def project_dir_name(cwd: str) -> str:
    """Claude Code's ``projects/`` folder for *cwd*: every non-alphanumeric char → ``-``.

    ``/private/tmp/bridge-scratch`` → ``-private-tmp-bridge-scratch`` (spike S-SEND);
    :func:`livestatus.project_slug`, the one slug rule every transcript lookup shares.
    """
    return livestatus.project_slug(cwd)


def resolve_cwd(cwd: str) -> str:
    """*cwd* with every symlink resolved, as Claude Code records it; ``""`` stays ``""``.

    ``os.path.realpath("")`` would be the CALLER's cwd, never the session's.
    """
    return os.path.realpath(cwd) if cwd else cwd


def expected_transcript_path(config_dir: str, cwd: str, session_id: str) -> Path:
    """Where Claude Code WILL write *session_id*'s transcript under account *config_dir*.

    A fresh session has no transcript until its first prompt (spike S-SEND); this is the
    path the file appears at. An empty *config_dir* means the default account. Claude Code
    names the project folder after the RESOLVED cwd (``/tmp/x`` on macOS lands under
    ``-private-tmp-x``), so *cwd* goes through :func:`resolve_cwd` first (tp#2170 B6).
    """
    if config_dir:
        home = Path(config_dir).expanduser()
    else:
        from ..config import claude_home  # pylint: disable=import-outside-toplevel

        home = claude_home()
    return home / "projects" / project_dir_name(resolve_cwd(cwd)) / f"{session_id}.jsonl"


@dataclass(frozen=True)
class Anchor:
    """A transcript's identity + size before an action; scans read only what follows.

    ``inode == 0`` is the anchor of a transcript that does not exist yet (a fresh
    session before its first prompt): any file that appears there is accepted.
    """

    path: Path
    inode: int
    size: int

    @classmethod
    def take(cls, path: Path) -> Anchor:
        st = path.stat()
        return cls(path, st.st_ino, st.st_size)

    @classmethod
    def take_or_fresh(cls, path: Path) -> Anchor:
        """:meth:`take`, or ``(inode 0, size 0)`` when *path* does not exist yet."""
        try:
            return cls.take(path)
        except FileNotFoundError:
            return cls(path, 0, 0)


class TranscriptReplaced(RuntimeError):
    """The transcript's inode changed since the anchor was taken."""


def read_appended(path: Path, inode: int, offset: int) -> list[Located]:
    """Complete records written at or after byte *offset* (inode must still match).

    With ``inode == 0`` (a fresh-session anchor) every inode is valid and a file that has
    not appeared yet reads as no records.
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        if inode == 0:
            return []
        raise
    if inode and st.st_ino != inode:
        raise TranscriptReplaced(str(path))
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read()
    return _parse_lines(data, offset, strict=False)


# --------------------------------------------------------------------------- text


def normalise(text: str) -> str:
    """NFC, CRLF/CR → LF, trailing whitespace per line dropped, outer whitespace stripped.

    The input ledger's ``ccc-text-sha-v1`` contract: changing it is a new ``norm`` value.
    """
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def text_sha(text: str) -> str:
    """sha256 hex of :func:`normalise` (*text*) — the delivery correlation key."""
    return hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()


#: A bracketed paste as Claude Code stores it in a prompt record (``user``,
#: ``queue-operation/enqueue``, ``attachment/queued_command``): the pasted text between
#: ``<pasted_content id="…">`` and a closing tag carrying the same id.
PASTED_CONTENT_RE = re.compile(
    r'<pasted_content(?: id="(?P<id>[^"]*)")?>\n?(?P<body>.*?)\n?'
    r'</pasted_content(?(id) id="(?P=id)")>',
    re.DOTALL,
)


def unwrap_pastes(text: str) -> str:
    """*text* with every ``<pasted_content>`` wrapper replaced by the text it wraps.

    ``ccc send`` types its message as one bracketed paste; a long one is recorded
    wrapped, so the sha of the raw record text never equals the sha of what was sent.
    """
    return PASTED_CONTENT_RE.sub(lambda m: m.group("body"), text)


def _payload_text(content: Any) -> str | None:
    """A message content (str or block list) as plain text; None if it holds no text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(parts) if parts else None
    return None


#: Correlation kinds of a delivered prompt.
KIND_USER = "user"
KIND_ENQUEUE = "queue-operation/enqueue"
KIND_QUEUED = "attachment/queued_command"


def prompt_record(record: dict[str, Any]) -> tuple[str, str] | None:
    """``(kind, text)`` for the record shapes a delivered prompt can take, else None.

    ``user`` (typed at an idle prompt), ``queue-operation/enqueue`` (typed while busy),
    ``attachment/queued_command`` (the queue draining it). Background-task notices
    (``<task-notification>``) and peer / task-notification queued commands are never a
    delivered prompt.
    """
    rtype = record.get("type")
    if record.get("isSidechain"):
        return None
    text: str | None = None
    kind = ""
    if rtype == "user" and not record.get("isMeta"):
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            return None
        text, kind = _payload_text(content), KIND_USER
    elif rtype == "queue-operation" and record.get("operation") == "enqueue":
        text, kind = str(record.get("content") or ""), KIND_ENQUEUE
    elif rtype == "attachment":
        att = record.get("attachment")
        if (
            isinstance(att, dict)
            and att.get("type") == "queued_command"
            and att.get("commandMode") in (None, "prompt")
        ):
            origin = att.get("origin")
            if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
                return None
            text, kind = _payload_text(att.get("prompt")), KIND_QUEUED
    if text is None or text.lstrip().startswith(TASK_NOTIFICATION_PREFIX):
        return None
    return kind, text


def is_turn_end_marker(record: dict[str, Any]) -> bool:
    """A ``system`` record Claude Code writes when a turn ended."""
    return record.get("type") == "system" and record.get("subtype") in END_SYSTEM_SUBTYPES


def is_end_stop(record: dict[str, Any]) -> bool:
    """An assistant record whose ``stop_reason`` ends the turn."""
    if record.get("type") != "assistant" or record.get("isSidechain"):
        return False
    message = record.get("message")
    return isinstance(message, dict) and message.get("stop_reason") in END_STOP_REASONS


def ask_tool_uses(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``AskUserQuestion`` ``tool_use`` blocks of a main-chain assistant record."""
    if record.get("type") != "assistant" or record.get("isSidechain"):
        return []
    return [
        b
        for b in _blocks(record)
        if b.get("type") == "tool_use" and b.get("name") == ASK_TOOL and b.get("id")
    ]


def tool_result_ids(record: dict[str, Any]) -> set[str]:
    """The ``tool_use_id`` of every ``tool_result`` block in a user record."""
    if record.get("type") != "user":
        return set()
    return {
        str(b.get("tool_use_id"))
        for b in _blocks(record)
        if b.get("type") == "tool_result" and b.get("tool_use_id")
    }


@dataclass(frozen=True)
class AskResult:
    """The answer to one AskUserQuestion call."""

    is_error: bool
    answers: dict[str, str]


def ask_result(record: dict[str, Any], tool_use_id: str) -> AskResult | None:
    """The answer in *record* to the call *tool_use_id*, else None.

    Read from the top-level ``toolUseResult.answers`` (never from the tool_result text).
    A cancelled picker yields ``is_error=True`` and no answers.
    """
    if record.get("type") != "user" or record.get("isSidechain"):
        return None
    block = next(
        (
            b
            for b in _blocks(record)
            if b.get("type") == "tool_result" and str(b.get("tool_use_id")) == tool_use_id
        ),
        None,
    )
    if block is None:
        return None
    result = record.get("toolUseResult")
    answers = result.get("answers") if isinstance(result, dict) else None
    clean = {str(k): str(v) for k, v in answers.items()} if isinstance(answers, dict) else {}
    return AskResult(bool(block.get("is_error")) or not clean, clean)


def is_interrupt(record: dict[str, Any]) -> bool:
    """A user record carrying Claude Code's interrupt marker."""
    if record.get("type") != "user":
        return False
    content = _content(record)
    texts = (
        [content]
        if isinstance(content, str)
        else [str(b.get("text") or "") for b in _blocks(record) if b.get("type") == "text"]
    )
    return any(t.strip() in INTERRUPT_MARKERS for t in texts)


# --------------------------------------------------------------------------- inspect scan


def _content(record: dict[str, Any]) -> Any:
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    content = _content(record)
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def _is_main(record: dict[str, Any]) -> bool:
    return not record.get("isSidechain") and not record.get("isMeta")


def _typed_prompt(record: dict[str, Any]) -> str | None:
    """Text of a prompt typed at the idle prompt, or None."""
    if record.get("type") != "user" or not _is_main(record):
        return None
    if record.get("isCompactSummary"):
        return None
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    content = _content(record)
    if isinstance(content, str):
        text = content
    else:
        blocks = _blocks(record)
        if not blocks or any(b.get("type") == "tool_result" for b in blocks):
            return None
        text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
    text = text.strip()
    if not text or text.startswith(TASK_NOTIFICATION_PREFIX) or text in INTERRUPT_MARKERS:
        return None
    return text


def _is_task_notice(record: dict[str, Any]) -> bool:
    """A main-chain ``user`` record whose content is a ``<task-notification>`` (a background
    task ending — e.g. a staff wait — starts a turn with it). Never a human prompt."""
    if record.get("type") != "user" or not _is_main(record):
        return False
    content = _content(record)
    if isinstance(content, str):
        text = content
    else:
        blocks = _blocks(record)
        if not blocks or any(b.get("type") == "tool_result" for b in blocks):
            return False
        text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
    return text.lstrip().startswith(TASK_NOTIFICATION_PREFIX)


def _queued_prompt(record: dict[str, Any]) -> str | None:
    """Text of a prompt queued while busy and absorbed into the turn, or None."""
    if record.get("type") != "attachment" or not _is_main(record):
        return None
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    if attachment.get("commandMode") != "prompt":
        return None
    origin = attachment.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    prompt = attachment.get("prompt")
    if isinstance(prompt, list):
        prompt = "\n".join(
            str(b.get("text") or "")
            for b in prompt
            if isinstance(b, dict) and b.get("type") == "text"
        )
    text = str(prompt or "").strip()
    return text or None


def _answer(record: dict[str, Any]) -> str | None:
    """An AskUserQuestion answer rendered as ``"<question>"="<answer>"`` pairs, or None."""
    if record.get("type") != "user" or not _is_main(record):
        return None
    result = record.get("toolUseResult")
    if not isinstance(result, dict):
        return None
    questions, answers = result.get("questions"), result.get("answers")
    if not isinstance(questions, list) or not isinstance(answers, dict):
        return None
    pairs = [
        f'"{q.get("question")}"="{answers[q.get("question")]}"'
        for q in questions
        if isinstance(q, dict) and q.get("question") in answers
    ]
    return ", ".join(pairs) or None


@dataclass
class PendingAsk:
    """An AskUserQuestion call without a tool_result."""

    tool_use_id: str
    questions: list[dict[str, Any]]
    #: The assistant text written since the last tool result before this call (where
    #: the ``**Decision brief**`` block lives).
    preceding_text: str = ""


@dataclass
class Scan:
    """What one pass over the transcript found."""

    last_prompt: str | None = None
    reply_parts: list[str] = field(default_factory=list)
    #: Assistant text since the last tool result / human input (``PendingAsk.preceding_text``).
    recent_parts: list[str] = field(default_factory=list)
    reply_anchor: str | None = None  # uuid of the record holding the latest reply text
    todo_anchor: str | None = None  # uuid of the record holding the to-do list
    turn_open: bool = False
    pending: list[PendingAsk] = field(default_factory=list)


def _scan_user(s: Scan, record: dict[str, Any], answered: set[str]) -> None:
    """A user record: tool results keep the turn open, an interrupt closes it."""
    for block in _blocks(record):
        if block.get("type") == "tool_result":
            answered.add(str(block.get("tool_use_id")))
            s.turn_open = True
            s.recent_parts = []
    if is_interrupt(record):
        s.turn_open = False
        s.pending = []


def _scan_assistant(s: Scan, record: dict[str, Any], answered: set[str]) -> None:
    """An assistant record (one content block): reply text, tool calls, end of turn."""
    s.pending = [p for p in s.pending if p.tool_use_id not in answered]
    uuid = str(record.get("uuid"))
    for block in _blocks(record):
        if block.get("type") == "text" and str(block.get("text") or "").strip():
            text = str(block["text"]).strip()
            s.reply_parts.append(text)
            s.recent_parts.append(text)
            s.reply_anchor = uuid
            if any(TODO_HEADING_RE.match(line) for line in text.splitlines()):
                s.todo_anchor = uuid
        elif block.get("type") == "tool_use":
            if block.get("name") == ASK_TOOL:
                questions = (block.get("input") or {}).get("questions") or []
                s.pending.append(
                    PendingAsk(str(block.get("id")), list(questions), "\n\n".join(s.recent_parts))
                )
            s.turn_open = True
    message = record.get("message")
    if isinstance(message, dict) and message.get("stop_reason") in END_STOP_REASONS:
        s.turn_open = False


def scan(records: list[dict[str, Any]]) -> Scan:
    """One ordered pass: human inputs, reply text, turn open/closed, pending asks."""
    s = Scan()
    answered: set[str] = set()
    for record in records:
        if record.get("isSidechain"):
            continue
        human = _typed_prompt(record) or _queued_prompt(record) or _answer(record)
        if human is not None:
            s.last_prompt = human
            s.reply_parts = []
            s.recent_parts = []
            s.reply_anchor = s.todo_anchor = None
            s.turn_open = True
            s.pending = []
        elif _is_task_notice(record):
            # a notice starts a turn (not a human input: last_prompt stays); an enqueued
            # notice (``queue-operation/enqueue``) alone does not
            s.turn_open = True
        rtype = record.get("type")
        if rtype == "user":
            _scan_user(s, record, answered)
        elif rtype == "assistant" and not record.get("isMeta"):
            _scan_assistant(s, record, answered)
        elif is_turn_end_marker(record):
            s.turn_open = False
    last_asst_ids = _last_assistant_tool_ids(records)
    s.pending = [
        p for p in s.pending if p.tool_use_id not in answered and p.tool_use_id in last_asst_ids
    ]
    return s


def _last_assistant_tool_ids(records: list[dict[str, Any]]) -> set[str]:
    """tool_use ids of the last assistant API message (one message = several records)."""
    last_id: str | None = None
    ids: set[str] = set()
    for record in records:
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        message = record.get("message")
        msg_id = message.get("id") if isinstance(message, dict) else None
        if msg_id != last_id:
            last_id, ids = msg_id, set()
        ids.update(str(b.get("id")) for b in _blocks(record) if b.get("type") == "tool_use")
    return ids


# --------------------------------------------------------------------------- decisions


@dataclass
class Question:
    """One decision question with its options and (optional) recommendation.

    ``raw_labels`` are the labels exactly as the tool call carries them (a
    ``(Recommended)`` marker included) — the strings ``toolUseResult.answers`` holds.
    """

    text: str
    multi_select: bool
    options: list[dict[str, str | None]]
    recommendation: str | None = None
    reason: str | None = None
    raw_labels: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        return {"text": self.text, "multi_select": self.multi_select, "options": self.options}


def _strip_recommended(label: str) -> tuple[str, bool]:
    stripped, n = RECOMMENDED_RE.subn("", label)
    return stripped.strip(), n > 0


def ask_questions(pending: PendingAsk) -> list[Question]:
    """Questions of a pending AskUserQuestion call."""
    out: list[Question] = []
    for q in pending.questions:
        if not isinstance(q, dict):
            continue
        options: list[dict[str, str | None]] = []
        raw: list[str] = []
        rec = reason = None
        for opt in q.get("options") or []:
            if not isinstance(opt, dict):
                continue
            raw.append(str(opt.get("label", "")))
            label, recommended = _strip_recommended(str(opt.get("label", "")))
            consequence = str(opt.get("description") or "").strip() or None
            options.append({"label": label, "consequence": consequence})
            if recommended and rec is None:
                rec, reason = label, consequence
        out.append(
            Question(
                text=str(q.get("question", "")).strip(),
                multi_select=bool(q.get("multiSelect")),
                options=options,
                recommendation=rec,
                reason=reason,
                raw_labels=raw,
            )
        )
    return out


def raw_question_texts(pending: PendingAsk) -> list[str]:
    """The questions' text exactly as the call carries it (the ``answers`` keys)."""
    return [str(q.get("question", "")) for q in pending.questions if isinstance(q, dict)]


def _top_level_split(text: str, sep: str) -> list[str]:
    """Split *text* on *sep* outside (), [] and {}."""
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    parts.append(text[start:])
    return parts


def _label(text: str) -> str:
    text = text.strip().rstrip(".?!,;:").strip()
    return text[:1].upper() + text[1:] if text else text


def _explicit_options(body: str) -> tuple[str, list[tuple[str, str | None, bool]]] | None:
    """``(question, [(label, consequence, recommended)])`` from ``a) … b) …`` markers."""
    markers = list(OPTION_MARKER_RE.finditer(body))
    if len(markers) < 2 or markers[0].group(1) != "a":
        return None
    letters = [m.group(1) for m in markers]
    if letters != [chr(ord("a") + i) for i in range(len(letters))]:
        return None
    question = body[: markers[0].start()].strip().rstrip(":").strip()
    options: list[tuple[str, str | None, bool]] = []
    for i, m in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(body)
        seg = body[m.end() : end].strip().rstrip(",;").strip()
        seg = re.sub(r"\s+or$", "", seg)
        seg, recommended = _strip_recommended(seg)
        head, *tail = CONSEQUENCE_SPLIT_RE.split(seg, maxsplit=1)
        consequence = tail[0].strip().rstrip(".") if tail else None
        options.append((_label(head), consequence or None, recommended))
    return question, options


def _marker_options(body: str) -> list[tuple[str, str | None, bool]] | None:
    """``[(label, None, recommended)]`` from ``A (1, recommended), B (2), or C (3)`` markers.

    The markers must count ``1..n`` (n ≥ 2); the labels run from the last ``": "`` before
    the first marker (the stem's end) through the marker list, joined by ``,`` / ``, or`` /
    ``or``; text after the last marker (``, for tp#N``) belongs to no label. ``None`` when
    the line has no such markers.
    """
    marks = list(NUM_OPTION_MARKER_RE.finditer(body))
    if len(marks) < 2 or [int(m.group("n")) for m in marks] != list(range(1, len(marks) + 1)):
        return None
    colon = body.rfind(": ", 0, marks[0].start())
    prev = colon + 2 if colon >= 0 else 0
    options: list[tuple[str, str | None, bool]] = []
    for m in marks:
        seg = OPTION_JOIN_RE.sub("", body[prev : m.start()]).strip()
        options.append((_label(seg), None, bool(m.group("rec"))))
        prev = m.end()
    return options if all(label for label, _c, _r in options) else None


def _or_options(question: str) -> list[tuple[str, str | None, bool]]:
    """Options from a top-level ``X or Y`` split of the question sentence (else [])."""
    core = question.strip().rstrip("?").strip()
    parts = _top_level_split(core, " or ")
    if len(parts) < 2:
        return []
    lead = _top_level_split(parts[0], ": ")
    parts[0] = lead[-1]
    out: list[tuple[str, str | None, bool]] = []
    for part in parts:
        label, recommended = _strip_recommended(part.strip().strip(","))
        out.append((_label(label), None, recommended))
    return out


def _heading_level(line: str) -> int:
    """The markdown heading level of *line* (0 = not a heading)."""
    m = HEADING_LEVEL_RE.match(line)
    return len(m.group(1)) if m else 0


def section_lines(text: str, heading: re.Pattern[str]) -> list[str] | None:
    """The lines under the LAST *heading* line of *text* (``None`` when there is none).

    The section runs to the next heading of the same or a higher level, so the
    ``### tp#N …`` group headings of a ``## To-do list`` stay inside it.
    """
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if heading.match(line)]
    if not starts:
        return None
    level = _heading_level(lines[starts[-1]]) or 6
    section: list[str] = []
    for line in lines[starts[-1] + 1 :]:
        found = _heading_level(line)
        if found and found <= level:
            break
        section.append(line)
    return section


def todo_questions(reply: str) -> list[Question]:
    """Questions from ``You [decision]:`` lines in the last ``## To-do list`` section."""
    section = section_lines(reply, TODO_HEADING_RE) or []
    out: list[Question] = []
    for line in section:
        m = TODO_DECISION_RE.match(line)
        if not m:
            continue
        body = BRIEF_REF_RE.sub("", m.group(1)).strip()
        rec: str | None = None
        reason: str | None = None
        rm = RECOMMEND_SENTENCE_RE.search(body)
        if rm:
            rec = rm.group("rec").strip()
            reason = rm.group("why").strip() if rm.group("why") else None
            body = body[: rm.start()].strip()
        explicit = _explicit_options(body)
        marked_opts = _marker_options(body) if explicit is None else None
        if explicit is not None:
            question, opts = explicit
        elif marked_opts is not None:
            question, opts = body, marked_opts
        else:
            question, opts = body, _or_options(body)
        marked = [(label, cons) for label, cons, recommended in opts if recommended]
        if marked:
            rec, reason = marked[0]
        out.append(
            Question(
                text=question,
                multi_select=False,
                options=[{"label": label, "consequence": cons} for label, cons, _r in opts],
                recommendation=rec,
                reason=reason,
                raw_labels=[label for label, _c, _r in opts],
            )
        )
    return out


def _brief_block(lines: list[str]) -> str | None:
    """*lines* joined (trailing blanks dropped), capped at :data:`BRIEF_MAX` head-first."""
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    text = "\n".join(lines).strip()
    return cap_head(text, BRIEF_MAX) if text else None


def decision_brief_blocks(text: str) -> list[tuple[str | None, str]]:
    """Every ``**Decision brief**`` block of *text* as ``(title, raw block)``, in order.

    ``title`` is the parenthesised head title (``**Decision brief (Q1: cache)**`` →
    ``"Q1: cache"``), ``None`` for a bare head. A block is its opening line plus every
    following line up to a heading, another bold title line, or a blank line whose next
    non-blank line is not a labelled brief line (:data:`BRIEF_LABEL_RE`) — so a question
    written after the block is not swallowed. Each block is ≤ :data:`BRIEF_MAX`.
    """
    lines = text.splitlines()
    out: list[tuple[str | None, str]] = []
    for start, head in enumerate(lines):
        m = DECISION_BRIEF_HEAD_RE.match(head)
        if not m:
            continue
        block = [head]
        rest = lines[start + 1 :]
        for i, line in enumerate(rest):
            if HEADING_RE.match(line) or BOLD_TITLE_RE.match(line):
                break
            if not line.strip():
                after = next((x for x in rest[i + 1 :] if x.strip()), "")
                if not BRIEF_LABEL_RE.match(after):
                    break
            block.append(line)
        raw = _brief_block(block)
        if raw:
            title = m.group("title")
            out.append((title.strip() if title is not None else None, raw))
    return out


def decision_brief(text: str) -> str | None:
    """The LAST ``**Decision brief**`` block of *text* (:func:`decision_brief_blocks`)."""
    blocks = decision_brief_blocks(text)
    return blocks[-1][1] if blocks else None


def pair_free_briefs(text: str, decisions: list[dict[str, Any]]) -> None:
    """Fill each brief-less action of *decisions* with a free brief block of *text*.

    *decisions* are the ``decision`` actions in order; one that already has its
    ``## Decision briefs`` entry keeps it. A ``Q<n>`` / ``D<n>`` in a block's title pairs
    it with the n-th line (the last such block wins). Without numbered titles, the
    untitled blocks pair by order with the still brief-less lines when both counts are
    equal. Otherwise ONE leftover untitled block attaches to the ONE leftover line without
    a ``(brief D<n>)`` marker (tp#1635 B10: a bare brief next to a numbered one); with
    more of either, those lines get no block — no guessing.
    """
    numbered: dict[int, str] = {}
    spare: list[str] = []
    for title, raw in decision_brief_blocks(text):
        num = BRIEF_TITLE_NUM_RE.search(title or "")
        if num:
            numbered[int(num.group(1))] = raw
        else:
            spare.append(raw)
    for n, action in enumerate(decisions, 1):
        if action["brief"] is None:
            action["brief"] = numbered.get(n)
    pending = [a for a in decisions if a["brief"] is None]
    if not numbered and spare and len(spare) == len(pending):
        for action, raw in zip(pending, spare, strict=True):
            action["brief"] = raw
        return
    unmarked = [a for a in pending if a["brief_ref"] is None]
    if len(spare) == 1 and len(unmarked) == 1:
        unmarked[0]["brief"] = spare[0]


def decision_briefs(reply: str) -> dict[str, str]:
    """``{"D1": raw entry, …}`` from the last ``## Decision briefs`` section of *reply*."""
    section = section_lines(reply, DECISION_BRIEFS_HEADING_RE)
    if not section:
        return {}
    out: dict[str, str] = {}
    ref: str | None = None
    entry: list[str] = []
    for line in [*section, "**D0 end**"]:
        m = BRIEF_ENTRY_RE.match(line)
        if m:
            if ref is not None and ref not in out:
                block = _brief_block(entry)
                if block:
                    out[ref] = block
            ref, entry = m.group("ref").upper(), [line]
        elif ref is not None:
            entry.append(line)
    return out


def todo_actions(reply: str, final: str | None = None) -> list[dict[str, Any]]:
    """Every ``You [kind]: text`` line of the last ``## To-do list`` of *reply*.

    One ``{kind, text, tp_id, brief_ref, brief}`` per line, in order: ``kind`` is the
    bracket's content lower-cased (``decision``, ``sudo``, ``ui|login`` …), ``text`` the
    line after the colon without its ``(brief D<n>)`` marker (kept when a question id
    follows it or shares its parentheses, :data:`BRIEF_TAIL_RE`), ``tp_id`` the first
    ``tp#N`` of the line or else of its ``### tp#N …`` group heading, ``brief_ref`` the
    ``D<n>`` and ``brief`` the matching ``## Decision briefs`` entry (``None`` when absent).

    A ``decision`` line whose ``(brief D<n>)`` matches no entry falls back to a free
    ``**Decision brief**`` block of *final* — the turn's final assistant text part
    (default: *reply*), so an earlier, answered picker's brief never counts — paired by
    :func:`pair_free_briefs`; ``brief_ref`` stays as written (``None`` without a marker).
    """
    section = section_lines(reply, TODO_HEADING_RE)
    if section is None:
        return []
    briefs = decision_briefs(reply)
    group_tp: int | None = None
    out: list[dict[str, Any]] = []
    for line in section:
        if HEADING_RE.match(line):
            tp = TP_ID_RE.search(line)
            group_tp = int(tp.group(1)) if tp else None
            continue
        m = TODO_ACTION_RE.match(line)
        if not m:
            continue
        kind = "|".join(k.strip().lower() for k in m.group("kind").split("|") if k.strip())
        text = m.group("text").strip()
        ref_m = BRIEF_REF_RE.search(text)
        found = ref_m or BRIEF_TAIL_RE.search(text)
        ref = found.group("ref").upper() if found else None
        if ref_m:
            text = text[: ref_m.start()].rstrip()
        tp = TP_ID_RE.search(text)
        out.append(
            {
                "kind": kind,
                "text": text,
                "tp_id": int(tp.group(1)) if tp else group_tp,
                "brief_ref": ref,
                "brief": briefs.get(ref) if ref else None,
            }
        )
    decisions = [a for a in out if a["kind"] == "decision"]
    if any(a["brief"] is None for a in decisions):
        pair_free_briefs(reply if final is None else final, decisions)
    return out


def decision_id(anchor: str, questions: list[Question]) -> str:
    """sha256 over compact JSON ``[anchor, [[text, multi_select, [labels…]]…]]``."""
    payload = [
        anchor,
        [[q.text, q.multi_select, [o["label"] for o in q.options]] for q in questions],
    ]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _combine(questions: list[Question], attr: str) -> str | None:
    values = [(i, getattr(q, attr)) for i, q in enumerate(questions, 1) if getattr(q, attr)]
    if not values:
        return None
    if len(questions) == 1:
        return str(values[0][1])
    return "; ".join(f"{i}) {v}" for i, v in values)


def recent_summary(reply: str) -> str:
    """Fallback summary: first 3 sentences of *reply* (headings dropped), ≤ 800 chars."""
    text = " ".join(
        line.strip() for line in reply.splitlines() if line.strip() and not HEADING_RE.match(line)
    )
    summary = " ".join(SENTENCE_SPLIT_RE.split(text)[:3]).strip()
    return cap_head(summary, SUMMARY_MAX)


def cap_head(text: str, limit: int) -> str:
    """*text* cut to *limit* chars, head kept (``…`` marks the cut)."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def cap_tail(text: str, limit: int) -> str:
    """*text* cut to *limit* chars, tail kept (``…`` marks the cut)."""
    return text if len(text) <= limit else "…" + text[-(limit - 1) :]


@dataclass
class Inspection:  # pylint: disable=too-many-instance-attributes  # one field per inspect fact
    """Everything ``ccc inspect`` derives from one transcript."""

    transcript_state: str  # idle | busy | waiting
    last_reply: str  # full text of the current turn's reply (uncapped)
    last_prompt: str  # full last human input (uncapped)
    pending: list[PendingAsk]
    questions: list[Question]
    source: str | None
    anchor: str | None
    #: ``You [kind]`` lines of the current turn's to-do list (:func:`todo_actions`).
    actions: list[dict[str, Any]] = field(default_factory=list)
    #: The pending picker's ``**Decision brief**`` block (:func:`decision_brief`).
    brief: str | None = None
    #: A main-chain turn is open (``turn_open`` or a pending picker), from the transcript
    #: alone — whatever the live registry says.
    turn_active: bool = False

    def decision(self, state: str, summary: str) -> dict[str, Any] | None:
        """The §6 ``decision`` object (``None`` when there is none in *state*)."""
        if self.source == "todo_line" and state != "idle":
            return None
        if not self.questions or not self.source or not self.anchor:
            return None
        return {
            "decision_id": decision_id(self.anchor, self.questions),
            "source": self.source,
            "questions": [q.public() for q in self.questions],
            "recommendation": _combine(self.questions, "recommendation"),
            "recommendation_reason": _combine(self.questions, "reason"),
            "context": {"aim": None, "ticket": None, "recent_summary": summary},
        }


def inspect(records: list[dict[str, Any]]) -> Inspection:
    """Parse *records* into an :class:`Inspection` (state from the transcript alone)."""
    s = scan(records)
    reply = "\n\n".join(s.reply_parts)
    if s.pending:
        state = "waiting"
    elif s.turn_open:
        state = "busy"
    else:
        state = "idle"
    questions: list[Question] = []
    source = anchor = None
    if len(s.pending) == 1:
        questions = ask_questions(s.pending[0])
        source, anchor = "ask_user_question", s.pending[0].tool_use_id
    elif state == "idle" and s.todo_anchor:
        questions, source, anchor = todo_questions(reply), "todo_line", s.todo_anchor
    return Inspection(
        transcript_state=state,
        last_reply=reply,
        last_prompt=s.last_prompt or "",
        pending=s.pending,
        questions=questions,
        source=source,
        anchor=anchor,
        actions=todo_actions(reply, s.reply_parts[-1]) if s.todo_anchor else [],
        brief=decision_brief(s.pending[0].preceding_text) if len(s.pending) == 1 else None,
        turn_active=bool(s.turn_open or s.pending),
    )


def inspect_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The reference ``data`` object of ``ccc inspect -j`` (transcript state, fallback
    summary, no AIM) — what the S-INSPECT fixtures pin."""
    ins = inspect(records)
    return {
        "state": ins.transcript_state,
        "last_reply": cap_tail(ins.last_reply, LAST_REPLY_MAX),
        "last_prompt": cap_head(ins.last_prompt, LAST_PROMPT_MAX),
        "decision": ins.decision(ins.transcript_state, recent_summary(ins.last_reply)),
    }


def iter_records(located: Iterable[Located]) -> list[dict[str, Any]]:
    """The bare records of *located*."""
    return [loc.record for loc in located]
