#!/usr/bin/env python3
"""The last reply of a session that hands off at a planned break.

The person is away then: what they have not read yet is the reply that ended the turn before
the Stop block asked for the handoff, not what the old session writes while it hands off.
:func:`collect` takes that text from the transcript, :func:`render` puts it into the handoff,
and the successor's first message shows it (:func:`continue_session.preamble`).

When Stop hooks blocked the same turn more than once, the text before EACH block counts: after
a failed first try only the earliest one is the report. Text after the last block never counts.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first

import unicodedata
from pathlib import Path
from typing import Any

from . import planned_break

KEY = "last_reply"  # the record's kind and its key: ``continue-session facts <source> -k …``
SHOWN_CHARS = 4000  # how much of the text the handoff shows; the record keeps all of it
HEAD = "- last reply of the old session"
NO_TEXT = "the turn before the handoff had no text"


def _is_block(row: dict[str, Any]) -> bool:
    """Is *row* what a Stop hook wrote to keep the session going?"""
    text = planned_break.row_text(row).lstrip()
    return bool(row.get("isMeta")) and text.startswith(planned_break.STOP_HEAD)


def _starts_turn(row: dict[str, Any]) -> bool:
    """Is the ``user`` *row* the prompt of a turn, typed or sent by a machine? A tool result
    and the summary of a compaction are inside one; so is a meta row without an origin."""
    if row.get("isCompactSummary"):
        return False
    if row.get("isMeta"):
        return bool(row.get("turnOrigin"))
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return not (
        isinstance(content, list)
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def texts_before(rows: list[dict[str, Any]], anchor: str) -> list[str]:
    """The last assistant text before each Stop block of the turn that the *anchor* block
    ended, in order (none = the turn has no text). :class:`planned_break.Unproven` when the
    anchor row is missing."""
    at = next((n for n, row in enumerate(rows) if row.get("uuid") == anchor), -1)
    if not anchor or at < 0:
        raise planned_break.Unproven("the Stop block that asked is not in the transcript")
    found: list[str] = []
    message, text = "", ""  # the reply that stands last so far, one row per text block
    for row in rows[: at + 1]:
        if row.get("isSidechain"):
            continue
        if row.get("type") == "user":
            if _is_block(row):
                found += [text] if text else []
                message, text = "", ""
            elif _starts_turn(row):
                found, message, text = [], "", ""
        elif row.get("type") == "assistant" and not row.get("isApiErrorMessage"):
            part = planned_break.row_text(row).strip()
            if part:
                held = row.get("message")
                name = str(held.get("id") or "") if isinstance(held, dict) else ""
                text = f"{text}\n\n{part}" if name and name == message else part
                message = name
    return list(dict.fromkeys(found))


def _plain(text: str) -> str:
    """*text* without what a handoff refuses: control characters and broken surrogates."""
    text = text.replace("\r\n", "\n").encode("utf-8", "replace").decode("utf-8")
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def collect(transcript: Path | None, anchor: str) -> dict[str, Any]:
    """The fields of the ``last_reply`` record. Never raises: a transcript that cannot be read
    leaves an empty ``text`` and a ``why``, which stops no handoff."""
    try:
        texts = texts_before(planned_break.read_rows(transcript), anchor)
    except planned_break.Unproven as exc:
        return {"text": "", "why": str(exc)}
    return {"text": _plain("\n\n".join(texts)), "why": "" if texts else NO_TEXT}


def command(ref: str) -> str:
    """The command that prints the whole record of the old session *ref*."""
    return f"ccc continue-session facts {ref} -k {KEY}"


def cut_line(ref: str) -> str:
    """The indented line that ends a shortened reply."""
    return f"    … (cut: the whole text: {command(ref)})"


def render(fields: dict[str, Any], ref: str) -> list[str]:
    """The lines of the record in the handoff, the text indented so that no line of it opens
    a section."""
    text = str(fields.get("text") or "")
    if not text.strip():
        return [f"{HEAD}: none ({fields.get('why') or NO_TEXT})"]
    lines = [f"    {line}".rstrip() for line in text[:SHOWN_CHARS].splitlines()]
    cut = [cut_line(ref)] if len(text) > SHOWN_CHARS else []
    return [f"{HEAD}, word for word:", *lines, *cut]
