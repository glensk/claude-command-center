#!/usr/bin/env python3
"""The decision brief of every open ``You [decision]`` line, for the handoff.

A handoff carries the to-do list by code, but the brief that explains a question stands in
an earlier paragraph, often in an earlier message: later turns repeat only the line. This
module finds it, so that it does not depend on the outgoing model copying it:

1. the session's own messages, newest first (:func:`_from_transcript`);
2. the handoff the session itself was started from (*inherited* records);
3. the recorded question a facts provider returned (``brief`` of a ``you_line`` record, or a
   ``question`` record with its background).

Every open decision gives ONE ``decision_brief`` record. A brief that only probably belongs
to the line (same tp item, other words) is marked ``uncertain``; one that is not found has an
empty ``brief`` and the renderer names it as missing. The texts are scrubbed with the facts
snapshot and again with the handoff.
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
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .adapters import claude_bridge as bridge

BRIEF_MAX_CHARS = 4000
CUT = "\n… (cut: the full text is in the old session's transcript)"

#: A line that opens a brief: ``**Decision brief** (tp#7): Background: …``, ``**Decision brief
#: D1: title**``, ``**Decision brief (Q1: cache)**``, ``### Decision brief``. Not the section
#: heading ``## Decision briefs``.
_HEAD_RE = re.compile(
    r"^\s*(?:[->]\s+)?(?:#{1,6}\s*(?:\*\*)?|\*\*)\s*Decision brief\b(?P<rest>.*)$", re.IGNORECASE
)
#: The ``D<n>`` / ``Q<n>`` right after the head words, a tp id may stand before it.
_HEAD_REF_RE = re.compile(r"^[\s*:(–—/-]*(?:tp#\d+[\s,:/*()]*)*(?P<ref>[DQ]\d+)\b", re.IGNORECASE)
#: An entry of the ``## Decision briefs`` section: ``**D1 title**`` or ``### D1 title``.
_ENTRY_RE = re.compile(r"^\s*(?:\*\*|#{1,6}\s*(?:\*\*)?)(?P<ref>D\d+)\b", re.IGNORECASE)
_RULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_TP_RE = re.compile(r"\btp#(\d+)\b", re.IGNORECASE)
#: Any bracket of a line that points to its brief: ``(brief D1)``, ``(brief D1 above)``.
_BRIEF_NOTE_RE = re.compile(r"\((?P<note>[^()]*\bbrief\b[^()]*)\)", re.IGNORECASE)
_REF_RE = re.compile(r"\bD\d+\b", re.IGNORECASE)
_CARD_RE = re.compile(r"\btp#(?P<tp>\d+)/Q(?P<n>\d+)\b(?!-)", re.IGNORECASE)
_OWNER_RE = re.compile(r"^[\s\d.)*`_-]*you\s*\[[^\]]*\][^:]*:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class Decision:
    """One ``You [decision]`` line."""

    text: str  # without its ``You [decision]:`` head
    tp_id: int | None = None
    ref: str = ""  # the D<n> its bracket names
    card: int = 0  # the k of a ``tp#N/Qk`` card id

    @property
    def norm(self) -> str:
        """The text for a comparison: no brief bracket, no quoting, one case."""
        bare = _BRIEF_NOTE_RE.sub(" ", self.text)
        return " ".join(re.sub(r"[`*]", "", bare).split()).rstrip(" .;,").casefold()


@dataclass(frozen=True)
class Block:
    """One brief of a message: its text, the ``D<n>`` / ``Q<n>`` and tp ids of its head."""

    text: str
    ref: str = ""
    tps: frozenset[int] = frozenset()

    def names(self, tp_id: int | None) -> bool:
        """Does the brief name *tp_id* anywhere?"""
        return tp_id is not None and str(tp_id) in _TP_RE.findall(self.text)


@dataclass(frozen=True)
class Found:
    """A brief for a decision; *sure* = the message itself ties it to that line."""

    text: str
    sure: bool
    origin: str = ""


@dataclass
class Message:
    """A to-do list with the briefs written since the list before it."""

    decisions: list[Decision]
    blocks: list[Block]
    origin: str = ""
    pairs: dict[int, Found] = field(default_factory=dict)


# ---------------------------------------------------------------------------- parsing


def _decision(text: str, tp_id: int | None = None) -> Decision:
    note = _BRIEF_NOTE_RE.search(text)
    ref = _REF_RE.search(note.group("note")) if note else None
    card = _CARD_RE.search(text)
    if card:
        tp_id = int(card.group("tp"))
    elif tp_id is None:
        named = _TP_RE.search(text)
        tp_id = int(named.group(1)) if named else None
    return Decision(
        text, tp_id, ref.group(0).upper() if ref else "", int(card.group("n")) if card else 0
    )


def decisions_of(message: str) -> list[Decision] | None:
    """The decision lines of the last to-do list of *message* (``None`` = no list)."""
    if bridge.section_lines(message, bridge.TODO_HEADING_RE) is None:
        return None
    out = []
    for action in bridge.todo_actions(message):
        if "decision" in action["kind"].split("|"):
            text = action["text"]
            if action["brief_ref"] and not bridge.BRIEF_TAIL_RE.search(text):
                text += f" (brief {action['brief_ref']})"  # the bridge cut the marker
            out.append(_decision(text, action["tp_id"]))
    return out


def blocks_of(message: str) -> list[Block]:
    """Every brief of *message*, whole: up to the next brief, heading, rule or ``You`` line.

    What stands between is kept (options, free paragraphs): a sentence too many does no harm,
    a missing one does."""
    out: list[Block] = []
    head: tuple[str, str] | None = None  # (reference, first line)
    lines: list[str] = []
    section = 0  # the level of the open ``## Decision briefs`` heading

    def close() -> None:
        nonlocal head, lines
        text = "\n".join(lines).strip()
        if head is not None and text:
            tps = frozenset(int(n) for n in _TP_RE.findall(head[1]))
            out.append(Block(text, head[0], tps))
        head, lines = None, []

    for line in message.splitlines():
        level = _level(line)
        free = _HEAD_RE.match(line)
        entry = _ENTRY_RE.match(line) if section else None
        if bridge.DECISION_BRIEFS_HEADING_RE.match(line):
            close()
            section = level
        elif free or entry:
            close()
            ref = _HEAD_REF_RE.match(free.group("rest")) if free else entry
            head, lines = (ref.group("ref").upper() if ref else "", line), [line]
        elif level or _RULE_RE.match(line) or bridge.TODO_ACTION_RE.match(line):
            close()
            section = section if level > section else 0
        elif head is not None:
            lines.append(line)
    close()
    return out


def _level(line: str) -> int:
    """The markdown heading level of *line* (0 = no heading)."""
    found = bridge.HEADING_LEVEL_RE.match(line)
    return len(found.group(1)) if found else 0


def _join(blocks: Iterable[Block]) -> str:
    return "\n\n".join(dict.fromkeys(b.text for b in blocks))


# ---------------------------------------------------------------------------- pairing


def _fits(block: Block, decision: Decision) -> bool:
    """May *block* explain *decision*, going by the tp ids of its head?"""
    return not block.tps or decision.tp_id is None or decision.tp_id in block.tps


def _may_fit(block: Block, decision: Decision) -> bool:
    """The same by every tp id of the whole brief: one that names only other items is no guess."""
    return block.names(decision.tp_id) or not _TP_RE.search(block.text)


def pair(decisions: Sequence[Decision], blocks: Sequence[Block]) -> dict[int, Found]:
    """``{index of a decision: its brief}`` within one message.

    By reference (a line without one is the n-th), then by a tp id only one line has, then by
    order when the counts are equal.
    Whatever is left takes the briefs left over, as *uncertain*."""
    found: dict[int, Found] = {}
    used: set[int] = set()

    def take(index: int, picks: list[int], sure: bool = True) -> None:
        if picks:
            found[index] = Found(_join(blocks[p] for p in picks), sure)
            used.update(picks)

    numbered = len({b.ref for b in blocks if b.ref}) == len(decisions)

    for i, one in enumerate(decisions):
        refs = {one.ref} if one.ref else {f"D{i + 1}", f"Q{one.card or i + 1}"}
        tied = bool(one.ref or one.card) or numbered
        # a number several lines share, or one that fits no count, needs the tp id as well
        by_item = not tied or (one.ref and sum(d.ref == one.ref for d in decisions) > 1)
        take(
            i,
            [
                p
                for p, b in enumerate(blocks)
                if b.ref in refs and _fits(b, one) and (not by_item or b.names(one.tp_id))
            ],
            tied,
        )
    for i, one in enumerate(decisions):
        if i not in found and sum(d.tp_id == one.tp_id for d in decisions) == 1:
            free = [p for p, b in enumerate(blocks) if p not in used and not b.ref]
            take(i, [p for p in free if one.tp_id in blocks[p].tps])
    pending = [i for i in range(len(decisions)) if i not in found]
    spare = [p for p, b in enumerate(blocks) if p not in used and not b.ref]
    if len(pending) == len(spare) and all(
        _fits(blocks[p], decisions[i]) for i, p in zip(pending, spare, strict=True)
    ):
        for i, p in zip(pending, spare, strict=True):
            take(i, [p])
        return found
    for i in pending:
        ref = decisions[i].ref  # unused with this number: several lines name it
        numbers = [p for p, b in enumerate(blocks) if ref and b.ref == ref and p not in used]
        picks = [blocks[p] for p in numbers or spare if _may_fit(blocks[p], decisions[i])]
        if picks:
            found[i] = Found(_join(picks), False)
    return found


def _in_message(one: Decision, message: Message) -> Found | None:
    """The brief *message* has for the open line *one* (``None`` = none)."""
    same_item = [i for i, d in enumerate(message.decisions) if d.tp_id == one.tp_id]
    for i, other in enumerate(message.decisions):
        if other.norm == one.norm:
            return message.pairs.get(i)
    if one.tp_id is not None and len(same_item) == 1 and same_item[0] in message.pairs:
        hit, other = message.pairs[same_item[0]], message.decisions[same_item[0]]
        return Found(hit.text, hit.sure and bool(one.ref) and other.ref == one.ref)
    owned = {d.ref for d in message.decisions if d.ref}
    by_ref = [b for b in message.blocks if one.ref and b.ref == one.ref and b.ref not in owned]
    by_ref = [b for b in by_ref if _fits(b, one)]
    if by_ref:
        return Found(_join(by_ref), any(b.names(one.tp_id) for b in by_ref))
    named = [b for b in message.blocks if one.tp_id in b.tps]
    return Found(_join(named), False) if named else None


# ---------------------------------------------------------------------------- sources


def _texts(transcript: Path) -> list[tuple[str, str]]:
    """``(when, text)`` of the main-chain replies that can matter, in order. The WHOLE file is
    read: a question may be hours older than the tail the other facts come from."""
    out: list[tuple[str, str]] = []
    with transcript.open("rb") as handle:
        for raw in handle:
            if b'"assistant"' not in raw or (b"ecision" not in raw and b"o-do list" not in raw):
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") != "assistant":
                continue
            message = row.get("message")
            if row.get("isSidechain") or not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            if isinstance(content, str) and content.strip():
                out.append((_when(row.get("timestamp")), content))
    return out


def _when(stamp: object) -> str:
    try:
        return f"{datetime.fromisoformat(str(stamp)).astimezone():%Y-%m-%d %H:%M}"
    except ValueError:
        return ""


def _messages(texts: Sequence[tuple[str, str]]) -> tuple[list[Message], list[Block]]:
    """The to-do lists in order, each with its briefs, and the briefs after the last one."""
    out: list[Message] = []
    blocks: list[Block] = []
    for when, text in texts:
        blocks += blocks_of(text)
        decisions = decisions_of(text)
        if decisions is None:
            continue
        origin = f"the old session's message of {when}" if when else "the old session's message"
        out.append(Message(decisions, blocks, origin, pair(decisions, blocks)))
        blocks = []
    return out, blocks


def _search(one: Decision, messages: Iterable[Message]) -> Found | None:
    """The newest sure brief, else the newest uncertain one."""
    maybe: Found | None = None
    for message in messages:
        hit = _in_message(one, message)
        if hit is not None:
            hit = Found(hit.text, hit.sure, message.origin)
            if hit.sure:
                return hit
            maybe = maybe or hit
    return maybe


def _inherited(records: Iterable[dict[str, Any]]) -> list[Message]:
    """The ``decision_brief`` records of the handoff this session came from."""
    out = []
    for record in records:
        if record.get("kind") != "decision_brief":
            continue
        fields = record.get("fields") or {}
        brief = str(fields.get("brief") or "")
        if not brief:
            continue
        one = _decision(str(fields.get("question") or ""), fields.get("tp_id"))
        found = Found(brief, not fields.get("uncertain"))
        block = Block(brief, tps=frozenset({one.tp_id} if one.tp_id is not None else ()))
        out.append(Message([one], [block], "the handoff the old session started from", {0: found}))
    return out


def _question_text(detail: object) -> str:
    """The brief of one recorded question (a provider's ``question`` record; "" = none)."""
    if not isinstance(detail, dict) or not detail.get("background"):
        return ""
    lines = [str(detail.get("text") or ""), f"Background: {detail['background']}"]
    for option in detail.get("option_details") or []:
        if isinstance(option, dict):
            label, about = option.get("label"), option.get("description")
            lines.append(f"{option.get('letter')}) {label}: {about}")
    lines += [
        f"{name}: {detail[key]}"
        for name, key in (
            ("Recommendation", "recommended"),
            ("Because", "because"),
            ("Why it matters", "why"),
        )
        if detail.get(key)
    ]
    return "\n".join(line for line in lines if line)


def _recorded(one: Decision, facts: Iterable[dict[str, Any]]) -> Found | None:
    """The brief a facts provider returned for *one*."""
    maybe: list[str] = []
    for fact in facts:
        fields = fact.get("fields") or {}
        if fact.get("kind") == "you_line" and fields.get("brief"):
            if _provider_decision(fields).norm.startswith(one.norm):
                return Found(str(fields["brief"]), True, "the recorded question")
        elif fact.get("kind") == "question" and one.tp_id and fields.get("tp_id") == one.tp_id:
            text = _question_text(fields.get("detail"))
            if text and one.card and fields.get("index") == one.card:
                return Found(text, True, "the recorded question")
            maybe += [text] if text else []
    if len(maybe) == 1:
        return Found(maybe[0], False, "the recorded question")
    return None


def _provider_decision(fields: dict[str, Any]) -> Decision:
    return _decision(_OWNER_RE.sub("", str(fields.get("text") or "")).strip("` "))


# ---------------------------------------------------------------------------- records


def collect(
    transcript: Path | None,
    facts: Sequence[dict[str, Any]] = (),
    inherited: Iterable[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The fields of one ``decision_brief`` record per open decision of the session.

    Open are the decision lines of its last to-do list; a line that only a provider's
    ``you_line`` record knows counts too."""
    try:
        messages, late = _messages(_texts(transcript)) if transcript is not None else ([], [])
    except OSError:
        messages, late = [], []
    now = list(messages[-1].decisions) if messages else []
    for fact in facts:
        fields = fact.get("fields") or {}
        if fact.get("kind") == "you_line" and fields.get("decision"):
            one = _provider_decision(fields)
            if not any(one.norm.startswith(known.norm) for known in now):
                now.append(one)
    if late and messages:
        origin = messages[-1].origin.replace("message of", "message after")
        messages.append(Message(now, late, origin, pair(now, late)))
    newest_first = [*reversed(messages), *_inherited(inherited)]
    out = []
    for one in now:
        hit = _search(one, newest_first)
        if hit is None or not hit.sure:
            recorded = _recorded(one, facts)
            hit = recorded if hit is None or (recorded and recorded.sure) else hit
        text = hit.text if hit else ""
        if len(text) > BRIEF_MAX_CHARS:
            text = text[: BRIEF_MAX_CHARS - len(CUT)].rstrip() + CUT
        out.append(
            {
                "question": one.text,
                "tp_id": one.tp_id,
                "brief": text,
                "origin": hit.origin if hit else "",
                "uncertain": bool(hit and not hit.sure),
            }
        )
    return out


def render(fields: dict[str, Any]) -> list[str]:
    """The lines of one record in the handoff. The brief is indented, so that no line of it can
    open a section."""
    question = " ".join(str(fields.get("question") or "").split())
    brief = str(fields.get("brief") or "")
    if not brief:
        return [
            f"- ⚠ decision brief NOT FOUND for `You [decision]: {question}` — write a new one "
            "before you ask again"
        ]
    note = str(fields.get("origin") or "")
    if fields.get("uncertain"):
        note += "; NOT CERTAIN that it belongs to this question, check it"
    head = f"- decision brief for `You [decision]: {question}` ({note}):"
    return [head, *(f"    {line}".rstrip() for line in brief.splitlines())]
