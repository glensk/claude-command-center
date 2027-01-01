"""A background shell that an ended subagent left behind (:mod:`command_center.ended_agents`).

Regression: a shell hung for hours after the subagent that had launched it died of an API
error, and ``continue-session start -X`` refused every retry over "a background Bash task
shell is running". Every doubt must keep that refusal.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from continuestub import SID, _Clock, _Harness, _outside
from inflightstub import _c6_bash, _c6_shell

from command_center import cli, continue_session, inflight
from command_center.adapters import claude as claude_adapter
from command_center.store import Store

AGENT = "a78a387816be96e26"
SHELL_PID = 19085
COMMAND = "cd /repo; python3 - <<'E'\n\tprint('x – y')\nE\nls -a | grep cache"
REASON = "a background Bash task shell is running"


def _heredoc_argv(command: str) -> str:
    """The shell of a here-document command as ``ps`` prints it: no ``< /dev/null``."""
    shown = command.replace("\n", "\\012").replace("\t", "\\011").replace("'", "'\"'\"'")
    return _c6_shell(shown).replace(" < /dev/null", "")


def _notice(status: str = "failed", *, at: str = "17:16:47.068", note: str = "") -> str:
    text = (
        f"<task-notification>\n<task-id>{AGENT}</task-id>\n<status>{status}</status>\n"
        f"<summary>Agent ended{note}</summary>\n</task-notification>"
    )
    return json.dumps(
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "timestamp": f"2027-01-01T{at}Z",
            "content": text,
        }
    )


def _send(to: str) -> str:
    use = {"type": "tool_use", "id": "u-send", "name": "SendMessage", "input": {"to": to}}
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [use]}})


def _said(at: str) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": f"2027-01-01T{at}Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
        }
    )


class _Scene:
    """One session: its main transcript, one agent's transcript and the process tree."""

    def __init__(self, main: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.main_path = main
        self.main: list[str] = [_notice()]
        self.agents = {
            AGENT: [*_c6_bash("b5g3", COMMAND, "Compile", background=False), _said("17:16:47.060")]
        }
        self.tree: dict[int, list[tuple[int, str]]] = {
            4242: [(SHELL_PID, _heredoc_argv(COMMAND))],
            SHELL_PID: [(23401, "eza -a")],
        }
        monkeypatch.setattr(claude_adapter, "_children_map", lambda: self.tree)

    @property
    def folder(self) -> Path:
        """Where the session's agent transcripts are."""
        return self.main_path.parent / self.main_path.stem / "subagents"

    def write(self) -> None:
        """Put the transcripts on disk."""
        self.main_path.write_text("\n".join(self.main) + "\n", encoding="utf-8")
        self.folder.mkdir(parents=True, exist_ok=True)
        for agent, lines in self.agents.items():
            (self.folder / f"agent-{agent}.jsonl").write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )

    def inventory(self, *, ended_agents: bool = True) -> inflight.Inventory:
        """The in-flight inventory of the scene as written."""
        return inflight.inventory(
            claude_adapter.ClaudeAdapter(), 4242, self.main_path, ended_agents=ended_agents
        )


@pytest.fixture(name="scene")
def _scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Scene:
    return _Scene(tmp_path / "s.jsonl", monkeypatch)


@pytest.mark.parametrize("status", ["completed", "failed", "killed"])
def test_shell_of_an_ended_agent_is_named_and_does_not_block(scene: _Scene, status: str) -> None:
    """Both process signals skip it, only on request, and the command is readable."""
    scene.main = [_notice(status), _notice(status)]  # queued, then delivered
    scene.write()
    inv = scene.inventory()
    assert inv.clear and inv.unknown_processes() == [] and inv.still_running() == []
    (line,) = inv.orphans()
    assert line.startswith(f"pid:{SHELL_PID} shell of ended subagent {AGENT}: cd /repo;")
    assert scene.inventory(ended_agents=False).reasons == [REASON]


def _unreadable(scene: _Scene) -> None:
    scene.agents["other"] = ['{"type": "assistant", "mess']


def _resumed(scene: _Scene) -> None:
    result = {"success": True, "resumedAgentId": AGENT}
    scene.main.append(json.dumps({"type": "user", "toolUseResult": result}))


def _repeat_after_resume(scene: _Scene) -> None:
    scene.main += [_send(AGENT), _notice()]


def _second_notice_keeps_alive(scene: _Scene) -> None:
    note = " a turn: stopped with background work of its own still running"
    scene.main.append(_notice("completed", at="17:17:00.000", note=note))


def _returned(scene: _Scene) -> None:
    record: dict[str, Any] = json.loads(scene.agents[AGENT][1])
    del record["toolUseResult"]["backgroundTaskId"]
    scene.agents[AGENT][1] = json.dumps(record)


def _main_session_shell(scene: _Scene) -> None:
    scene.agents[AGENT] = [_said("17:00:00.000")]
    scene.main += _c6_bash("b9", COMMAND, "x", background=False)


def _no_terminal_record(scene: _Scene) -> None:
    scene.main = [_said("17:20:00.000")]


_DOUBTS: dict[str, Callable[[_Scene], object]] = {
    "no-match": lambda s: s.tree.update({4242: [(SHELL_PID, _c6_shell("sleep 9"))]}),
    "longer-command": lambda s: s.tree.update(
        {4242: [(SHELL_PID, _heredoc_argv(COMMAND + "; git push"))]}
    ),
    "main-session-shell": _main_session_shell,
    "also-in-main": lambda s: s.main.extend(_c6_bash("b9", COMMAND, "x", background=False)),
    "also-in-another-agent": lambda s: s.agents.update(
        {"live1": _c6_bash("b9", COMMAND, "x", background=False)}
    ),
    "two-shells-one-call": lambda s: s.tree[4242].append((19099, _heredoc_argv(COMMAND))),
    "unreadable-agent-file": _unreadable,
    "call-returned": _returned,
    "no-terminal-record": _no_terminal_record,
    "other-status": lambda s: s.main.append(_notice("running")),
    "kept-alive": _second_notice_keeps_alive,
    "message-sent-after": lambda s: s.main.append(_send(AGENT)),
    "resumed": _resumed,
    "old-notice-repeated-after-resume": _repeat_after_resume,
    "agent-wrote-after": lambda s: s.agents[AGENT].append(_said("17:16:48.000")),
    "claude-below": lambda s: s.tree.update({23401: [(23402, "claude -p hi")]}),
}


@pytest.mark.parametrize("doubt", _DOUBTS.values(), ids=_DOUBTS.keys())
def test_every_doubt_keeps_the_veto(scene: _Scene, doubt: Callable[[_Scene], object]) -> None:
    """Fail closed: a shell that may be somebody's work is never skipped."""
    doubt(scene)
    scene.write()
    inv = scene.inventory()
    assert REASON in inv.reasons
    assert inv.orphans() == [] and inv.unknown_processes()


def test_a_resumed_agent_that_ended_again_counts_as_ended(scene: _Scene) -> None:
    scene.main += [_send(AGENT), _notice(at="17:30:00.000", note=" again")]
    scene.agents[AGENT].append(_said("17:29:59.000"))
    scene.write()
    assert scene.inventory().clear


def test_only_an_outside_start_passes_the_shell_and_names_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``start -X`` opens the transfer, with the shell in a note and in the handoff."""
    scene = _Scene(harness.tmp / "clean.jsonl", monkeypatch)
    scene.main.insert(0, harness.tmp.joinpath("clean.jsonl").read_text(encoding="utf-8").strip())
    scene.write()
    inside = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(inside) == 1
    assert "pid:19085 untracked shell" in capsys.readouterr().err
    assert harness.launches == []

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_sleep", _Clock(harness, grow_until=0).sleep)
    monkeypatch.setattr(continue_session, "_idle_block", lambda *_a: "")
    assert cli.main(_outside("-s", SID)) == 0
    named = f"pid:{SHELL_PID} shell of ended subagent {AGENT}"
    assert f"note: not counted as work, its agent has ended: {named}" in (capsys.readouterr().err)
    assert len(harness.launches) == 1
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    assert named in Path(transfer.handoff_path).read_text(encoding="utf-8")
