"""Shared transcript records of the Claude adapter tests (``test_adapter*.py``)."""

from __future__ import annotations

import json
from pathlib import Path

from command_center.models import CODEX_WORKFLOW_NAME


def _write_session(home: Path, pid: int, session_id: str, cwd: str, **extra: object) -> None:
    payload = {"pid": pid, "sessionId": session_id, "cwd": cwd, "status": "idle"}
    payload.update(extra)
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "sessions" / f"{pid}.json").write_text(json.dumps(payload), encoding="utf-8")


def _rec(**fields: object) -> str:
    return json.dumps(fields)


def _codex_marker_line() -> str:
    """A user record invoking the codex workflow command, newline-terminated."""
    content = f"<command-name>/{CODEX_WORKFLOW_NAME}</command-name>"
    return _rec(type="user", message={"role": "user", "content": content}) + "\n"


def _bg_bash_use(use_id: str, command: str, *, description: str = "") -> dict:
    """The assistant record carrying a ``run_in_background`` Bash ``tool_use``."""
    tool_input = {"command": command, "run_in_background": True}
    if description:
        tool_input["description"] = description
    tool_use = {"type": "tool_use", "id": use_id, "name": "Bash", "input": tool_input}
    return {"type": "assistant", "message": {"role": "assistant", "content": [tool_use]}}


def _bg_bash_result(use_id: str, task_id: str, content: str = "ok") -> dict:
    """The user record answering :func:`_bg_bash_use`: the launch's ``backgroundTaskId``."""
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": use_id, "content": content}],
        },
        "toolUseResult": {"stdout": "", "stderr": "", "backgroundTaskId": task_id},
    }


def _assistant_rec(model: object) -> str:
    """An assistant record carrying *model* (the shape ``last_model_in_file`` looks for)."""
    return _rec(
        type="assistant",
        message={"role": "assistant", "model": model, "content": [{"type": "text", "text": "x"}]},
    )
