"""``ccc inspect -b -N -j``: many sessions in one start, each answered as by a single call."""

from __future__ import annotations

import dataclasses
import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from bridgestub import World, ask, assistant, question, turn_end, user

from command_center import bridge_inspect, bridge_target, cli
from command_center.bridge_target import BridgeDeps
from command_center.models import LiveSession
from command_center.store import Store

BATCH = ["inspect", "-b", "-N", "-j"]


def _sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


LIVE, GONE, PICKER, TODO, MISSING, BROKEN, UNKNOWN = (_sid(n) for n in range(1, 8))
ALL = [LIVE, GONE, PICKER, TODO, MISSING, BROKEN, UNKNOWN]
TODO_REPLY = "All set.\n\n## To-do list\n\n1. You [decision]: Which cache? a) Local b) Shared"


class Machine:
    """Several sessions on one fake machine; ``deps`` is the factory every command calls."""

    def __init__(self, tmp: Path) -> None:
        self.world = World(tmp)
        self.live = {LIVE: "busy", PICKER: "waiting"}
        self.on_read: Callable[[str], None] = lambda session_id: None
        with Store(self.world.db) as store:
            for sid in ALL[:-1]:
                store.ensure(sid, cwd="/repo")
                store.update_fields(sid, aim=f"goal ü {sid[-1]}")
        self.write(LIVE, user("go"), assistant("Working on it.", stop=None))
        self.write(GONE, user("go"), *turn_end("Finished — all green."))
        self.write(PICKER, user("go"), ask("t1", [question("Which one?", ["A", "B"])]))
        self.write(TODO, user("go"), *turn_end(TODO_REPLY))
        self.path(BROKEN).write_text("{not json}\n", encoding="utf-8")

    def path(self, session_id: str) -> Path:
        return self.world.transcript.with_name(f"{session_id}.jsonl")

    def write(self, session_id: str, *records: dict[str, Any]) -> None:
        text = "".join(json.dumps(record) + "\n" for record in records)
        self.path(session_id).write_text(text, encoding="utf-8")

    def discover(self) -> list[LiveSession]:
        base = self.world.live()
        return [
            dataclasses.replace(base, session_id=sid, raw_status=status)
            for sid, status in self.live.items()
        ]

    def transcript(self, _cwd: str, session_id: str, _config_dir: str) -> Path:
        self.on_read(session_id)
        return self.path(session_id)

    def deps(self) -> BridgeDeps:
        return dataclasses.replace(
            self.world.deps(), discover=self.discover, transcript=self.transcript
        )


class _Stdin(io.StringIO):
    def isatty(self) -> bool:
        return False


@pytest.fixture(name="machine")
def _machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(tmp_path)
    monkeypatch.setattr(bridge_target, "default_deps", machine.deps)
    return machine


def _ccc(argv: list[str], stdin: str = "") -> int:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stdin", _Stdin(stdin))
        try:
            return cli.main(argv)
        except SystemExit as exc:
            return int(exc.code or 0)


def _batch(capsys: pytest.CaptureFixture[str], ids: list[str]) -> dict[str, str]:
    """``{id: envelope text}`` of a complete batch over *ids*; checks the line format."""
    assert _ccc(BATCH, "".join(f"{sid}\n" for sid in ids)) == 0
    first, *middle, last = capsys.readouterr().out.splitlines()
    assert json.loads(first) == {"batch": 1, "n": len(ids)}
    assert json.loads(last) == {"end": len(ids)}
    assert [json.loads(line) for line in middle[::2]] == [{"begin": sid} for sid in ids]
    assert [json.loads(line)["id"] for line in middle[1::2]] == ids
    return {
        sid: line.removeprefix(f'{{"id": "{sid}", "envelope": ').removesuffix("}")
        for sid, line in zip(ids, middle[1::2], strict=True)
    }


def test_batch_equals_single_calls(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    """A batch envelope drifting from the single call's by even one byte."""
    single = {}
    for sid in ALL:
        _ccc(["inspect", "-s", sid, "-N", "-j"])
        single[sid] = capsys.readouterr().out.removesuffix("\n")
    assert _batch(capsys, ALL) == single
    parsed = {sid: json.loads(text) for sid, text in single.items()}
    assert [parsed[sid]["data"]["state"] for sid in ALL[:4]] == ["busy", "idle", "waiting", "idle"]
    assert [parsed[sid]["data"]["live"] for sid in ALL[:4]] == [True, False, True, False]
    sources = [parsed[sid]["data"]["decision"]["source"] for sid in (PICKER, TODO)]
    assert sources == ["ask_user_question", "todo_line"]
    codes = [parsed[sid]["error"]["code"] for sid in ALL[4:]]
    assert codes == ["transcript_missing", "transcript_unknown", "unknown_session"]
    assert not machine.world.llm_calls


def test_batch_error_stays_with_its_session(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One session that crashes, cannot be printed or is huge taking the others' answers."""
    good = _batch(capsys, [GONE])[GONE]
    half_pair = json.loads('"cut \\ud83d"')
    machine.write(LIVE, user("go"), *turn_end(half_pair))
    machine.write(TODO, user("go"), *turn_end("long " * 200))
    monkeypatch.setattr(bridge_inspect, "ENVELOPE_MAX_BYTES", len(good.encode()))

    def crash(session_id: str) -> None:
        if session_id == PICKER:
            raise RuntimeError("boom")

    machine.on_read = crash
    found = _batch(capsys, [PICKER, LIVE, TODO, BROKEN, GONE])
    errors = [json.loads(found[sid])["error"] for sid in (PICKER, LIVE, TODO, BROKEN)]
    assert [error["code"] for error in errors] == [
        "internal",
        "internal",
        "too_large",
        "transcript_unknown",
    ]
    assert errors[0]["message"] == "RuntimeError: boom"
    assert found[GONE] == good


def test_begin_line_comes_before_the_reading(
    machine: Machine, capfd: pytest.CaptureFixture[str]
) -> None:
    """A caller's clock per session: ``begin`` must be out (flushed) before the reading, and
    the answer before the next session starts; a repeated id is read once."""
    seen: list[list[str]] = []
    machine.on_read = lambda _sid: seen.append(capfd.readouterr().out.splitlines())
    assert _ccc(BATCH, f"{GONE}\n\n {TODO} \r\n{GONE}") == 0
    assert [[json.loads(line) for line in lines][-1] for lines in seen] == [
        {"begin": GONE},
        {"begin": TODO},
    ]
    assert json.loads(seen[0][0]) == {"batch": 1, "n": 2}
    assert json.loads(seen[1][0])["id"] == GONE


@pytest.mark.parametrize(
    ("argv", "stdin", "code"),
    [
        ([*BATCH, "-s", GONE], GONE, "usage"),
        (["inspect", "-b", "-j"], GONE, "usage"),
        (BATCH, "\n", "usage"),
        (BATCH, "".join(f"{_sid(n)}\n" for n in range(201)), "usage"),
        (BATCH, f"{GONE}\n" * 2000, "usage"),  # never a silently cut list
        (BATCH, f"{GONE}\nnope\n", "invalid_session"),
    ],
)
def test_batch_usage_errors(
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    stdin: str,
    code: str,
) -> None:
    """A refused batch that already read a session, or that reads like an old ccc's refusal."""
    read: list[str] = []
    machine.on_read = read.append
    assert _ccc(argv, stdin) == 2
    (line,) = capsys.readouterr().out.splitlines()
    error = json.loads(line)["error"]
    assert error["code"] == code and "arguments are required" not in error["message"]
    assert not read


def test_batch_without_json_is_refused_on_stderr(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    """JSON on stdout for a caller that did not ask for it."""
    del machine
    assert _ccc(["inspect", "-b", "-N"], GONE) == 2
    out = capsys.readouterr()
    assert not out.out and "-j/--json" in out.err


def test_single_inspect_output_is_unchanged(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    """The batch form changing a byte of what every single caller parses."""
    assert _ccc(["inspect", "-s", GONE, "-N", "-j"]) == 0
    config_dir = json.dumps(str(machine.world.config_dir.resolve()))
    assert capsys.readouterr().out == (
        '{"schema_version": 1, "ok": true, "data": {"state": "idle", "live": false, '
        '"last_reply": "Finished — all green.", "last_prompt": "go", "decision": null, '
        '"cwd": "/repo", "config_dir": null, "account": null, "launch_profile": null, '
        '"actions": [], "brief": null, "turn_active": false, "raw_status": null}, '
        '"error": null}\n'
    )
    assert _ccc(["inspect", "-s", LIVE, "-N", "-j"]) == 0
    assert f'"config_dir": {config_dir}, "account": "claude"' in capsys.readouterr().out
    assert _ccc(["inspect", "-N", "-j"]) == 2
    assert capsys.readouterr().out == (
        '{"schema_version": 1, "ok": false, "data": null, "error": {"code": "usage", '
        '"message": "the following arguments are required: -s/--session"}}\n'
    )
