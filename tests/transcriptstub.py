"""A fake session transcript shared by the closer tests (``ccc close`` / ``close-now``).

:func:`record`, :func:`prompt` and :func:`reply` build the JSONL records of one session;
:class:`TranscriptWorld` is the base of each test module's faked world: the transcript file
plus the registry status sequence it replays.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def record(session_id: str, kind: str, uuid: str, **extra: Any) -> dict[str, Any]:
    """A main-chain transcript record of *session_id*."""
    base: dict[str, Any] = {
        "type": kind,
        "uuid": uuid,
        "isSidechain": False,
        "sessionId": session_id,
    }
    base.update(extra)
    return base


def prompt(session_id: str, uuid: str, text: str) -> dict[str, Any]:
    """A typed human prompt: opens a turn."""
    return record(
        session_id,
        "user",
        uuid,
        message={"role": "user", "content": text},
        origin={"kind": "human"},
        promptSource="typed",
    )


def reply(session_id: str, uuid: str, text: str) -> dict[str, Any]:
    """An ``end_turn`` assistant reply: closes the turn."""
    return record(
        session_id,
        "assistant",
        uuid,
        message={
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
        },
    )


@dataclass
class TranscriptWorld:
    """The transcript file and the registry statuses (the last one repeats) of one session."""

    transcript: Path
    statuses: list[str] = field(default_factory=lambda: ["idle"])

    def status(self) -> str:
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def append(self, entry: dict[str, Any]) -> None:
        with self.transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
