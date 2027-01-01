"""In-flight work.

The drain names its blocking shell (tp#2187), quote styles and the wake-wait doorbell.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from inflightstub import (
    _C6_KEEPWARM,
    _c6_bash,
    _c6_shell,
    _c6_transcript,
    _empty_transcript,
)

from command_center import inflight, snapshot
from command_center.adapters import claude as claude_adapter
from command_center.adapters.claude import background_work_split

# ---------------------------------------- tp#2187: the drain names the blocking shell


def test_drain_and_start_refusal_name_an_untracked_shells_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing and the ``start`` refusal show an untracked shell's command.

    Not just ``untracked shell``: one line, cut to :data:`inflight.BRIEF_WIDTH`, every
    assignment value masked (no env values on screen).
    """
    from command_center import continue_session

    orphan = "SECRET_TOKEN=s3cr3t timeout 560 tail -f /private/tmp/claude-501/p/s/tasks/" + (
        "x" * 120
    )
    transcript = _c6_transcript(
        tmp_path,
        _c6_bash("bkdcstgmr", _C6_KEEPWARM, "Arm keep-warm timer", background=True),
    )
    tree = {4242: [(98000, _c6_shell(_C6_KEEPWARM)), (98628, _c6_shell(orphan))]}
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: tree)
    inv = inflight.inventory(claude_adapter.ClaudeAdapter(), 4242, transcript)

    listing = continue_session._render_inflight(inv.to_dict())
    line = next(row for row in listing.splitlines() if "pid:98628" in row)
    assert "untracked shell: SECRET_TOKEN=… timeout 560 tail -f /private/tmp/claude-501/" in line
    assert "s3cr3t" not in listing
    brief = line.split("untracked shell: ", 1)[1]
    assert len(brief) == inflight.BRIEF_WIDTH and brief.endswith("…")
    assert inv.unknown_processes() == [f"pid:98628 untracked shell: {brief}"]


def test_current_quote_style_matches_its_transcript_item_and_the_doorbell_exemption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Current Claude Code writes a quote inside ``eval '…'`` as ``'"'"'`` (live ``ps``).

    tp#2187: the matcher reads it like the older ``'\\''`` style, so the shell matches its
    transcript item and the close-only doorbell exemption applies to it.
    """
    grep_cmd = "grep -n 'drain' /home/user/notes.md"
    doorbell = "staff wait -a 'dev-1'"
    argv_grep = _c6_shell("grep -n '\"'\"'drain'\"'\"' /home/user/notes.md")
    argv_bell = _c6_shell("staff wait -a '\"'\"'dev-1'\"'\"'")
    assert inflight.shell_command_from_argv(argv_grep) == grep_cmd
    assert inflight.shell_command_from_argv(argv_bell) == doorbell

    transcript = _c6_transcript(
        tmp_path,
        _c6_bash("bgrep0001", grep_cmd, "Find drain notes", background=True),
        _c6_bash("bbell0001", doorbell, "Doorbell", background=True),
    )
    tree = {4242: [(5100, argv_grep), (5200, argv_bell)]}
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: tree)
    adapter = claude_adapter.ClaudeAdapter()
    exempt = inflight.staff_doorbell("dev-1")
    inv = inflight.inventory(adapter, 4242, transcript, disposable_shell=exempt)
    kinds = {item.id: (item.kind, item.pid) for item in inv.items}
    assert kinds == {
        "bgrep0001": (inflight.KIND_SHELL, 5100),
        "bbell0001": (inflight.KIND_KEEPWARM, 5200),
    }

    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {4242: tree[4242][1:]})
    bell_only = _c6_transcript(
        tmp_path, _c6_bash("bbell0001", doorbell, "Doorbell", background=True)
    )
    assert inflight.inventory(adapter, 4242, bell_only, disposable_shell=exempt).clear
    assert not inflight.inventory(adapter, 4242, bell_only).clear


# --------------------------------------- tp#2172 C8: ps failure, keep-alive notifications


@pytest.mark.parametrize("failure", ["timeout", "oserror", "nonzero"])
def test_c8_a_failed_ps_is_unknown_never_idle(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-11-18 23:21Z: ``ps`` failed under load, the walk saw no children and the drain
    passed with the session's own pylint shell alive. A failed read now vetoes."""

    def _run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, float(kw["timeout"]))  # type: ignore[arg-type]
        if failure == "oserror":
            raise OSError("no ps")
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": None})
    monkeypatch.setattr(claude_adapter.subprocess, "run", _run)
    adapter = claude_adapter.ClaudeAdapter()
    assert claude_adapter._children_map() == {}
    assert adapter.process_scan_failed()
    inv = inflight.inventory(adapter, 4242, _empty_transcript(tmp_path))
    assert not inv.clear
    assert any("process table could not be read" in reason for reason in inv.reasons)
    # No live pid (nothing to walk): the process table is not consulted at all.
    assert inflight.inventory(adapter, 0, _empty_transcript(tmp_path)).clear


def test_c8_a_good_read_after_a_failed_one_in_the_window_still_vetoes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass whose first read failed is not cleared by a later good read."""
    monkeypatch.setattr(
        claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": time.monotonic()}
    )
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    inv = inflight.inventory(claude_adapter.ClaudeAdapter(), 4242, _empty_transcript(tmp_path))
    assert not inv.clear
    monkeypatch.setattr(
        claude_adapter,
        "_PROC_CACHE",
        {"ts": 0.0, "map": {}, "failed_at": time.monotonic() - 60.0},
    )
    assert inflight.inventory(
        claude_adapter.ClaudeAdapter(), 4242, _empty_transcript(tmp_path)
    ).clear


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def _agent_launch(agent: str, epoch: float) -> str:
    return json.dumps(
        {
            "type": "user",
            "timestamp": _iso(epoch),
            "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": agent},
            "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_" + agent}]},
        }
    )


def _agent_notification(agent: str, epoch: float, *, keepalive: bool) -> str:
    if keepalive:
        summary = f'Agent "{agent}" is waiting on its own background work'
        note = (
            "This agent stopped with background work of its own still running. It may "
            "resume when that work finishes, and the same task-id notifies again."
        )
    else:
        summary = f'Agent "{agent}" finished'
        note = "fires each time this agent stops with no live background children"
    content = (
        f"<task-notification>\n<task-id>{agent}</task-id>\n<status>completed</status>\n"
        f"<summary>{summary}</summary>\n<note>{note}</note>\n</task-notification>"
    )
    return json.dumps(
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "timestamp": _iso(epoch),
            "content": content,
        }
    )


def test_c8_keepalive_notification_keeps_the_agent_and_never_calls_the_counter_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-11-18 23:20:43Z: agent a8d6673e notified "waiting on its own background work";
    at 23:27:39Z the drain called the store counter (1, SubagentStart 177 s old) stale and
    cleared it while the agent ran. The keep-alive notification no longer ends the agent;
    the later "finished" one does."""
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    adapter = claude_adapter.ClaudeAdapter()
    now = time.time()
    agent = "a8d6673efdbaa0117"
    transcript = tmp_path / "s.jsonl"
    lines = [
        _agent_launch(agent, now - 1500),
        _agent_notification(agent, now - 400, keepalive=True),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    now_ms = int(now * 1000)
    kept = inflight.inventory(
        adapter,
        0,
        transcript,
        active_subagents=1,
        subagent_started_at=now_ms - 177_000,
        now_ms=now_ms,
    )
    assert not kept.clear and kept.stale_counter == 0
    assert any(agent in reason for reason in kept.reasons)

    lines.append(_agent_notification(agent, now - 5, keepalive=False))
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    done = inflight.inventory(
        adapter,
        0,
        transcript,
        active_subagents=1,
        subagent_started_at=now_ms - 177_000,
        now_ms=now_ms,
    )
    assert done.clear and done.stale_counter == 1


def test_c8_keepalive_without_a_sign_of_life_ends_after_the_stale_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old keep-alive notification counts as ended unless the subagent jsonl moved."""
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    now = time.time()
    old = now - claude_adapter.KEEPALIVE_STALE_S - 600
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(
        _agent_launch("ag1", old - 60)
        + "\n"
        + _agent_notification("ag1", old, keepalive=True)
        + "\n",
        encoding="utf-8",
    )
    assert background_work_split(transcript) == ([], [])
    jsonl = tmp_path / "s" / "subagents" / "agent-ag1.jsonl"
    jsonl.parent.mkdir(parents=True)
    jsonl.write_text("{}\n", encoding="utf-8")  # written just now: alive
    assert background_work_split(transcript) == (["ag1"], [])


# ------------------------------------- tp#2172 C9: a slow ps under load, the veto's read


def _ps_run_stub(
    outcomes: list[str], timeouts: list[float]
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """A ``subprocess.run`` for ``ps``: pops "timeout" / "ok" per call, logs each timeout."""

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append(float(kw["timeout"]))
        if (outcomes.pop(0) if outcomes else "ok") == "timeout":
            raise subprocess.TimeoutExpired(argv, timeouts[-1])
        return subprocess.CompletedProcess(argv, 0, "4242 1 claude\n", "")

    return _run


def test_c9_a_veto_read_gets_read_ps_timeout_and_one_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-11-20, load ~80: one ``ps -Ao pid=,ppid=,command=`` took 15.4 s; the 5 s read
    never cleared a ``-D`` drain. A veto pass reads with ``snapshot.read_ps``'s timeout and
    retries once; a display read keeps the short single read."""
    timeouts: list[float] = []
    monkeypatch.setattr(claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": None})
    monkeypatch.setattr(claude_adapter.subprocess, "run", _ps_run_stub(["timeout"], timeouts))
    adapter = claude_adapter.ClaudeAdapter()
    assert inflight.inventory(adapter, 4242, _empty_transcript(tmp_path)).clear
    assert timeouts == [snapshot.PS_TIMEOUT_SEC, snapshot.PS_TIMEOUT_SEC]

    timeouts.clear()
    monkeypatch.setattr(claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": None})
    monkeypatch.setattr(claude_adapter.subprocess, "run", _ps_run_stub(["timeout"], timeouts))
    assert claude_adapter._children_map() == {}
    assert timeouts == [5.0]


def test_c9_a_failed_read_anywhere_in_the_pass_keeps_it_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass longer than the C8 window (every read here is 100 s apart): its first read
    failed (both attempts), a later one was good — the pass stays unknown; the next is not."""
    timeouts: list[float] = []
    clock = iter(range(0, 100_000, 100))
    monkeypatch.setattr(
        claude_adapter,
        "time",
        SimpleNamespace(monotonic=lambda: float(next(clock)), time=time.time, sleep=time.sleep),
    )
    monkeypatch.setattr(claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": None})
    monkeypatch.setattr(
        claude_adapter.subprocess, "run", _ps_run_stub(["timeout", "timeout"], timeouts)
    )
    adapter = claude_adapter.ClaudeAdapter()
    inv = inflight.inventory(adapter, 4242, _empty_transcript(tmp_path))
    assert inv.reasons == [inflight.REASON_PS_UNREADABLE] and inv.ps_unknown_only
    assert len(timeouts) > 2  # later reads of the same pass were good
    assert inflight.inventory(adapter, 4242, _empty_transcript(tmp_path)).clear


def test_c9_drain_keeps_a_process_seen_running_before_ps_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first poll saw a child claude; every later read failed. Only the ps reason is
    left, yet a process was seen running: no ps-unknown verdict for the drain."""
    reads: list[dict[int, list[tuple[int, str]]]] = [{4242: [(5000, "claude -p work")]}] * 4
    monkeypatch.setattr(
        claude_adapter,
        "_children_map",
        lambda: reads.pop(0) if reads else snapshot.PsFailed(),
    )
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(
        inflight,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _s: None, time=time.time),
    )
    ok, inv = inflight.drain(
        claude_adapter.ClaudeAdapter(), 4242, _empty_transcript(tmp_path), timeout=10.0, poll=0
    )
    assert not ok and inv.reasons == [inflight.REASON_PS_UNREADABLE]
    assert inv.seen_running == [
        inflight.REASON_CHILD_CLAUDE,
        "pid:5000 child claude process: claude -p work",
    ]
    assert not inv.ps_unknown_only


# ------------------------------------- the own-session ``tp wake-wait`` doorbell (tp#2557)

_WW_SID = "0a1b2c3d-1111-2222-3333-444455556666"


_WW_OTHER = "ffffffff-9999-8888-7777-666655554444"


@pytest.mark.parametrize(
    "command",
    [
        f"tp wake-wait -S {_WW_SID}",
        f"tp wake-wait -S{_WW_SID}",
        f"tp wake-wait --session {_WW_SID}",
        f"tp wake-wait --session={_WW_SID}",
        f"tp wake-wait -S {_WW_SID} -t 600",
        f"tp wake-wait -t 600 -S {_WW_SID}",
        f"tp wake-wait -t600 -S {_WW_SID} -j",
        f"tp wake-wait -j -S {_WW_SID} --timeout 30",
        f"tp wake-wait --json --timeout=30 --session {_WW_SID}",
        f"/usr/local/bin/tp wake-wait -S {_WW_SID}",
        f"tp.py wake-wait -S {_WW_SID}",
        f"~/bin/tp.py wake-wait -S {_WW_SID} 2>&1",
        f"  tp wake-wait -S {_WW_SID} -t 5 -j 2>&1  ",
        f"tp wake-wait -S {_WW_OTHER} -S {_WW_SID}",  # the last one wins
        # the new spelling, whose long time flag is --seconds
        f"tp wake wait -S {_WW_SID}",
        f"/usr/local/bin/tp wake wait -t 28000 -S {_WW_SID}",
        f"tp wake wait --session={_WW_SID} --seconds 600 --json 2>&1",
        f"tp wake wait --seconds=600 -S {_WW_SID}",
    ],
)
def test_wake_wait_session_accepts_the_closed_grammar(command: str) -> None:
    assert inflight.wake_wait_session(command) == _WW_SID


@pytest.mark.parametrize(
    "command",
    [
        f"& ./build.sh tp wake-wait -S {_WW_SID}",
        f"tp wake-wait -S {_WW_SID} &",
        f"tp wake-wait -S {_WW_SID}\nmake slow",
        f"tp wake-wait -S {_WW_SID} > out.txt",
        f"tp wake-wait -S {_WW_SID} | tail -1",
        f"cd /x && tp wake-wait -S {_WW_SID}",
        f"A=1 tp wake-wait -S {_WW_SID}",
        f"tp wake-wait --sess {_WW_SID}",
        f"tp wake-wait -jS {_WW_SID}",
        "tp wake-wait -S $CLAUDE_CODE_SESSION_ID",
        'tp wake-wait -S "$CLAUDE_CODE_SESSION_ID"',
        "tp wake-wait",
        "tp wake-wait -S",
        "tp wake-wait -j",
        f"echo tp wake-wait -S {_WW_SID}",
        f"tp wake-wait -S {_WW_SID} -t soon",
        f"tp status -S {_WW_SID}",
        "tp wake wait",
        f"tp wake -S {_WW_SID}",
        f"tp wake take -S {_WW_SID}",
        f"tp wake wait -S {_WW_SID} && make slow",
        "",
    ],
)
def test_wake_wait_session_fails_closed(command: str) -> None:
    assert inflight.wake_wait_session(command) is None


def test_wake_wait_own_predicate_needs_the_full_literal_id() -> None:
    command = f"tp wake-wait -S {_WW_SID}"
    assert inflight.own_wake_wait(_WW_SID)(command) is True
    assert inflight.own_wake_wait(_WW_OTHER)(command) is False
    assert inflight.own_wake_wait(_WW_SID[:8])(command) is False
    assert inflight.own_wake_wait("")("tp wake-wait -S ") is False


def _ww_transcript(tmp_path: Path) -> Path:
    command = f"tp wake-wait -S {_WW_SID} -t 3600 -j"
    launch = _c6_bash("bww1", command, "Doorbell", background=True)
    return _c6_transcript(tmp_path, launch)


def test_wake_wait_transcript_waiter_is_keepwarm_for_the_own_session_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    transcript = _ww_transcript(tmp_path)
    adapter = claude_adapter.ClaudeAdapter()
    assert not inflight.inventory(adapter, 4242, transcript).clear
    own = inflight.inventory(
        adapter, 4242, transcript, disposable_shell=inflight.own_wake_wait(_WW_SID)
    )
    assert own.clear
    assert [(item.kind, item.id) for item in own.items] == [(inflight.KIND_KEEPWARM, "bww1")]
    other = inflight.inventory(
        adapter, 4242, transcript, disposable_shell=inflight.own_wake_wait(_WW_OTHER)
    )
    assert not other.clear


def test_wake_wait_process_is_a_veto_only_for_another_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = f"tp wake-wait -S {_WW_SID} -j"
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    tree = {4242: [(5100, _c6_shell(command))]}
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: tree)
    adapter = claude_adapter.ClaudeAdapter()
    assert not inflight.inventory(adapter, 4242, transcript).clear
    own = inflight.inventory(
        adapter, 4242, transcript, disposable_shell=inflight.own_wake_wait(_WW_SID)
    )
    assert own.clear
    other = inflight.inventory(
        adapter, 4242, transcript, disposable_shell=inflight.own_wake_wait(_WW_OTHER)
    )
    assert not other.clear


def test_wake_wait_drain_returns_true_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    monkeypatch.setattr(inflight.time, "sleep", lambda _s: pytest.fail("drain slept"))
    transcript = _ww_transcript(tmp_path)
    adapter = claude_adapter.ClaudeAdapter()
    ok, inv = inflight.drain(
        adapter,
        4242,
        transcript,
        timeout=60,
        poll=0,
        disposable_shell=inflight.own_wake_wait(_WW_SID),
    )
    assert ok and inv.clear
