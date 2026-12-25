#!/usr/bin/env python3
"""Prompts the source of a handoff gets while its successor accepts (tp#3656).

From the accept's last check (``hooks_at``) until the source is retired (``handed_off_to``)
nothing may undo the handoff any more, and the source still takes prompts. Its prompt hook
passes each one on (:func:`forward`); the accept shows them to the successor
(:func:`collect`, :func:`render`).

* **None is lost.** ``Store.record_late_message`` and the commit that retires the source are
  ordered by SQLite, and the accept reads the list after that commit: a recorded prompt is
  shown, one that came too late is blocked by the source's prompt hook with a pointer.
* **The source gets the prompt too**: the accept may still fail, and then only the source is
  left to answer. The successor is told so.
* **The text** is scrubbed like the handoff and kept in a 0600 file beside it; the database
  holds only its path. Without a scrubbed text the successor learns that a message exists.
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
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import Store

SCRUB_LIMIT_SEC = 8.0  # the source's prompt hook has 60 s in all
CONTEXT_MAX_CHARS = 8000  # Claude Code moves a longer hook context out into a file
LEDGER_WINDOW_MS = 120_000  # ccc writes its ledger row directly before it types

WITHHELD = "(a message came in but its text could not be passed on: read it in the old tab)"
#: Who sent a message (``from``), as the successor reads it.
SENDERS = {
    "tab": "typed into the old tab, the user's own words",
    "ccc": "sent into the old tab by ccc, NOT typed by the user",
    "session": "sent by another session, NOT the user's words",
    "unknown": "came into the old tab, sender not known",
}
_PEER_HEADS = (
    "<cross-session-message",
    "<agent-message",
    "Another Claude session sent a message",
)
_STOP_HEAD = "Stop hook feedback"


def _sender(store: Store, session_id: str, prompt: str, now: int) -> str:
    """Whose words *prompt* is: a key of :data:`SENDERS`."""
    from .bridge_delivery import stray_prefix

    if prompt.lstrip().startswith(_PEER_HEADS):
        return "session"
    try:
        rows = store.inputs_for(session_id, now - LEDGER_WINDOW_MS, now + 1)
        typed = any(r.state == "pending" and stray_prefix(r, prompt) is not None for r in rows)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return "unknown"
    return "ccc" if typed else "tab"


def _write_text(transfer: Any, prompt: str) -> str:
    """The path of the scrubbed text of *prompt* beside the handoff ("" = withheld)."""
    from . import handoff_doc

    try:
        text, refusal = handoff_doc.scrub_text(prompt, timeout=SCRUB_LIMIT_SEC)
        if refusal:
            return ""
        name = f"{transfer.transfer_id}.late-{uuid.uuid4().hex[:8]}.md"
        path = Path(transfer.handoff_path).with_name(name)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(text.encode("utf-8"))
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return ""  # the successor still learns that a message exists
    return str(path)


def forward(store: Store, session_id: str, prompt: str) -> bool:
    """Record *prompt* for the successor that is accepting *session_id*'s work now.

    ``False``: not recorded; the caller then asks whether the source is retired already."""
    from .models import now_ms

    transfer = store.active_transfer(session_id)
    if transfer is None or not transfer.hooks_at or not prompt.strip():
        return False
    if prompt.lstrip().startswith(_STOP_HEAD):
        return False
    now = now_ms()
    sender, file = _sender(store, session_id, prompt, now), _write_text(transfer, prompt)
    recorded = False
    try:
        recorded = store.record_late_message(
            transfer.transfer_id, {"at": now, "from": sender, "file": file}
        )
    finally:
        if file and not recorded:
            Path(file).unlink(missing_ok=True)
    return recorded


def collect(store: Store, transfer_id: str) -> list[dict[str, Any]]:
    """The recorded messages in the order they were sent: ``at``, ``from``, ``text``.

    Never raises (the accept has succeeded already): what cannot be read is announced."""
    try:
        transfer = store.get_transfer(transfer_id)
        entries = json.loads((transfer.late_messages if transfer else "") or "[]")
        entries.sort(key=lambda entry: entry["at"])
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return [{"at": 0, "from": "unknown", "text": WITHHELD}]
    found = []
    for entry in entries:
        try:
            text = Path(entry["file"]).read_text(encoding="utf-8") if entry["file"] else WITHHELD
        except (OSError, ValueError):
            text = WITHHELD
        found.append({"at": entry["at"], "from": entry["from"], "text": text})
    return found


def render(messages: list[dict[str, Any]]) -> str:
    """*messages* for the successor to read ("" = none). Each line of a message is quoted, so
    no message can imitate a header."""
    if not messages:
        return ""
    lines = [
        f"{len(messages)} message(s) reached the old session while you took over. Answer them: "
        "its tab closes. The old session got them too, so check whether it already acted."
    ]
    for number, message in enumerate(messages, 1):
        at = message["at"] / 1000
        when = f" at {datetime.fromtimestamp(at):%Y-%m-%d %H:%M:%S}" if at else ""
        lines.append(f"[{number}] {SENDERS.get(message['from'], SENDERS['unknown'])}{when}:")
        lines += [f"> {line}" for line in message["text"].splitlines()]
    return "\n".join(lines)


def render_for_context(messages: list[dict[str, Any]], transfer_id: str) -> str:
    """:func:`render` for a hook's context: a longer text is replaced by the command that
    prints it."""
    text = render(messages)
    if len(text) <= CONTEXT_MAX_CHARS:
        return text
    return (
        f"{len(messages)} message(s) reached the old session while you took over, too long to "
        f"show here. Read and answer them: ccc continue-session accept {transfer_id}"
    )
