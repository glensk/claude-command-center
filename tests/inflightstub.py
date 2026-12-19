"""Shared transcripts of the in-flight work tests (``test_inflight*.py``)."""

from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "inflight"
PARENT = FIXTURES / "proj" / "sess-0001.jsonl"


def _ps_table() -> dict[int, list[tuple[int, str]]]:
    """The fixture ``ps -Ao pid=,ppid=,command=`` as ``_children_map`` builds it."""
    children: dict[int, list[tuple[int, str]]] = {}
    for line in (FIXTURES / "ps.txt").read_text(encoding="utf-8").splitlines():
        pid, ppid, command = line.split(None, 2)
        children.setdefault(int(ppid), []).append((int(pid), command))
    return children


def _empty_transcript(tmp_path: Path) -> Path:
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    return transcript


# ---------------------------------------- the 4 drain aborts of tp#2172 M7 (C6)
#
# Reproduced from the transcripts (2026-11-07 … 11-10). In none of them did the keep-warm
# timer veto: its shell carries ``cc-keepwarm.sh`` in argv and is skipped, its only child
# is the exec'd ``keep-warm-guard.py``. The vetoing shell was work outside the main
# transcript (root cause 1) or the session's own timed-out foreground Bash (root cause 2).
# Argv shape: ``ps`` of the 5ad15521 abort (Claude Code, 2026-11-10); paths anonymised.

_C6_SID = "5ad15521-12e9-43d5-9d8d-06bee3a83c47"


_C6_PREFIX = (
    "/bin/zsh -c source /home/user/.claude/shell-snapshots/snapshot-zsh-1794324079121-dw3w3m.sh"
    f" 2>/dev/null || true && export CODEX_COMPANION_SESSION_ID='{_C6_SID}'\\012"
    "export CLAUDE_PLUGIN_DATA='/home/user/.claude/plugins/data/codex-openai-codex'\\012"
    ": && { shopt -u extglob || setopt NO_EXTENDED_GLOB NO_BARE_GLOB_QUAL; } >/dev/null 2>&1"
    " || true && "
)


_C6_KEEPWARM = f"~/.claude/hooks/cc-keepwarm.sh 3000 /home/user/.claude/projects/p/{_C6_SID}.jsonl"


def _c6_shell(command: str) -> str:
    """A Bash-tool shell's argv as ``ps -Ao command=`` printed it in the aborts."""
    return f"{_C6_PREFIX}eval '{command}' < /dev/null && pwd -P >| /tmp/claude-4f1a-cwd"


def _c6_bash(use_id: str, command: str, description: str, *, background: bool) -> list[str]:
    """The Bash ``tool_use`` record and its launch result (``backgroundTaskId`` = *use_id*)."""
    params: dict[str, object] = {"command": command, "description": description}
    if background:
        params["run_in_background"] = True
    use = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": f"u-{use_id}", "name": "Bash", "input": params}],
        },
    }
    launched: dict[str, object] = {"stdout": "", "stderr": "", "backgroundTaskId": use_id}
    if not background:
        launched["timedOutAfterMs"] = 120000  # moved to the background by the tool timeout
    result = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"u-{use_id}", "content": "…"}],
        },
        "toolUseResult": launched,
    }
    return [json.dumps(use), json.dumps(result)]


def _c6_transcript(tmp_path: Path, *records: list[str]) -> Path:
    transcript = tmp_path / f"{_C6_SID}.jsonl"
    lines = [line for pair in records for line in pair]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return transcript
