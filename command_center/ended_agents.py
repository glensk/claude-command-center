#!/usr/bin/env python3
"""Background shells left behind by a subagent that has provably ended (tp#3937).

A subagent's Bash call that was moved to the background outlives the subagent: its shell
stays a child of the session's ``claude`` process, its launch record is only in
``<transcript stem>/subagents/agent-<id>.jsonl``, and nobody is left to read its output.
:func:`ended_agent_shells` names such shells for ``ccc continue-session start -X``, whose
in-flight check (:mod:`inflight`) then does not count them. It signals nothing.

Every doubt answers "no such shell" (the shell still counts as work): no or more than one
Bash call with that command anywhere in the session (main transcript and every agent file),
a file that cannot be read or parsed, a call that already returned its result, an agent
whose last word is no terminal ``<task-notification>``, and any sign of life after it.
Stdlib-only at import time (:mod:`inflight` imports it lazily).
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
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The ``<status>`` words after which an agent does nothing more on its own.
TERMINAL_STATUSES = frozenset({"completed", "failed", "killed"})

_AGENT_FILE_RE = re.compile(r"agent-([A-Za-z0-9_-]+)\.jsonl")
_NOTICE_RE = re.compile(r"<task-notification>.*?</task-notification>", re.DOTALL)
_NOTICE_ID_RE = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
_NOTICE_STATUS_RE = re.compile(r"<status>\s*([A-Za-z_-]+)\s*</status>")

# How the Bash tool writes a single quote inside ``eval '…'`` (see ``inflight._EVAL_RE``),
# and what follows the closing quote: a here-document command has no ``< /dev/null``.
_QUOTE_FORMS = ("'\"'\"'", "'\\''")
_EVAL_ENDS = (" < /dev/null", " && pwd -P")


@dataclass(frozen=True)
class AgentShell:
    """The Bash call of an ended agent that a live shell still runs."""

    agent_id: str
    command: str
    description: str
    transcript: str  # the agent's own jsonl


#: The Bash calls that run one shell's command: ``(file, tool_use id)`` → the call's input.
_Calls = dict[tuple[Path, str], dict[str, Any]]


def _as_ps_prints(text: str) -> str:
    """*text* as macOS ``ps`` prints an argument: newline and tab in octal, other control
    characters as ``^X``."""
    out = []
    for char in text:
        code = ord(char)
        if char in "\n\t":
            out.append(f"\\{code:03o}")
        elif code < 32 or code == 127:
            out.append(f"^{chr(code ^ 64)}")
        else:
            out.append(char)
    return "".join(out)


def runs_command(argv: str, command: str) -> bool:
    """Whether the Bash-tool shell *argv* (from ``ps``) runs exactly *command*."""
    if not command.strip():
        return False
    shown = _as_ps_prints(command)
    return any(
        f"eval '{shown.replace(chr(39), quote)}'{end}" in argv
        for quote in _QUOTE_FORMS
        for end in _EVAL_ENDS
    )


def _records(path: Path) -> Iterator[dict[str, Any]]:
    """Every record of *path*; ``OSError`` / ``ValueError`` for anything unreadable."""
    with path.open("rb") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"{path.name}: a record is no object")
            yield record


def _agent_files(base: Path) -> list[Path]:
    """Every jsonl below *base*; ``OSError`` when a directory cannot be listed."""

    def _raise(exc: OSError) -> None:
        raise exc

    return [
        Path(folder) / name
        for folder, _dirs, names in os.walk(base, onerror=_raise)
        for name in sorted(names)
        if name.endswith(".jsonl")
    ]


def _collect_calls(path: Path, shells: dict[int, str], calls: dict[int, _Calls]) -> set[str]:
    """Add *path*'s Bash calls that run one of *shells* to *calls*; the ids of the calls
    whose result says they are over (no ``backgroundTaskId``)."""
    from .adapters import claude

    over: set[str] = set()
    for record in _records(path):
        # pylint: disable=protected-access  # the one reader of these transcript shapes
        for block in claude._content_blocks(record):
            params = block.get("input")
            if block.get("type") != "tool_use" or block.get("name") != "Bash":
                continue
            command = params.get("command") if isinstance(params, dict) else None
            if not isinstance(params, dict) or not isinstance(command, str):
                continue
            for pid, argv in shells.items():
                if runs_command(argv, command):
                    calls[pid][(path, str(block.get("id") or ""))] = params
        if record.get("type") == "user":
            result = record.get("toolUseResult")
            if not (isinstance(result, dict) and result.get("backgroundTaskId")):
                over |= claude._tool_result_use_ids(record)
    return over


def _notices(record: dict[str, Any], agent_id: str) -> list[str]:
    """The ``<task-notification>`` blocks of *record* that are about *agent_id* itself."""
    from .adapters import claude

    # pylint: disable-next=protected-access  # the one reader of these transcript shapes
    if agent_id not in claude._notification_task_ids(record):
        return []
    attachment, message = record.get("attachment"), record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    texts = [
        attachment.get("prompt") if isinstance(attachment, dict) else None,
        record.get("content"),
        content,
    ]
    if isinstance(content, list):
        texts += [block.get("text") for block in content if isinstance(block, dict)]
    found = []
    for text in texts:
        for notice in _NOTICE_RE.findall(text) if isinstance(text, str) else []:
            about = _NOTICE_ID_RE.search(notice)  # the first id; a later one is quoted text
            if about is not None and about.group(1) == agent_id:
                found.append(notice)
    return found


def _resumes(record: dict[str, Any], agent_id: str) -> bool:
    """Whether *record* starts, resumes or writes to *agent_id*."""
    from .adapters import claude

    result = record.get("toolUseResult")
    if isinstance(result, dict) and agent_id in (
        result.get("resumedAgentId"),
        result.get("revivedAgentId"),
        result.get("agentId"),
    ):
        return True
    # pylint: disable-next=protected-access  # the one reader of these transcript shapes
    for block in claude._content_blocks(record):
        params = block.get("input")
        if (
            block.get("type") == "tool_use"
            and block.get("name") == "SendMessage"
            and isinstance(params, dict)
            and params.get("to") == agent_id
        ):
            return True
    return False


def _ended_at(transcript: Path, agent_id: str) -> float:
    """When *agent_id* ended by *transcript*'s last word about it (epoch s; 0 = not proven).

    One notification is recorded up to three times (queued, taken, delivered): a repeat of a
    text already seen says nothing new, so it never ends an agent resumed in between.
    """
    from .adapters import claude

    ended = 0.0
    seen: set[str] = set()
    for record in _records(transcript):
        if _resumes(record, agent_id):
            ended = 0.0
        for notice in _notices(record, agent_id):
            if notice in seen:
                continue
            seen.add(notice)
            status = _NOTICE_STATUS_RE.search(notice)
            # pylint: disable=protected-access  # the keep-alive rule has one definition
            over = (
                status is not None
                and status.group(1).lower() in TERMINAL_STATUSES
                and not claude._KEEPALIVE_RE.search(notice.encode("utf-8", "replace"))
            )
            ended = claude._record_epoch(record) if over else 0.0
    return ended


def _wrote_after(path: Path, ended: float) -> bool:
    """Whether the agent file *path* has a record younger than *ended*: it was resumed."""
    from .adapters import claude

    # pylint: disable-next=protected-access  # the one reader of a record's timestamp
    return any(claude._record_epoch(record) > ended for record in _records(path))


def ended_agent_shells(transcript: Path, shells: dict[int, str]) -> dict[int, AgentShell]:
    """The *shells* (pid → argv) that an ended subagent of *transcript*'s session left behind.

    See the module docstring for what is never answered. ``{}`` when any file is unreadable.
    """
    if not shells:
        return {}
    base = transcript.parent / transcript.stem / "subagents"
    calls: dict[int, _Calls] = {pid: {} for pid in shells}
    out: dict[int, AgentShell] = {}
    try:
        if not base.is_dir():
            return {}
        over: set[str] = set()
        for path in [transcript, *_agent_files(base)]:
            over |= _collect_calls(path, shells, calls)
        keys = [key for found in calls.values() for key in found]
        for pid, found in calls.items():
            if len(found) != 1:
                continue
            ((path, use_id), params) = next(iter(found.items()))
            name = _AGENT_FILE_RE.fullmatch(path.name)
            if name is None or path.parent != base or use_id in over:
                continue
            if not use_id or keys.count((path, use_id)) != 1:  # one call is one shell
                continue
            ended = _ended_at(transcript, name.group(1))
            if ended <= 0 or _wrote_after(path, ended):
                continue
            out[pid] = AgentShell(
                name.group(1),
                str(params["command"]),
                str(params.get("description") or ""),
                str(path),
            )
    except (OSError, ValueError):
        return {}
    return out
