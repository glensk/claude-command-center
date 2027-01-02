"""``ccc close -A AGENT``: the staff close guard (tp#1790), from outside the session.

The faked world lives in ``closeworld.py``.
"""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest
from closeworld import (
    BG_SHELL,
    GID,
    PID,
    SHELL,
    SID,
    TTY,
    World,
    fake_ghostty,
    ghostty_row,
    install,
    make_prompt,
    make_record,
    make_reply,
    nothing_signalled,
    refused,
)

from command_center import bridge_cli, bridge_close, cli, handoff_close, staffrole
from command_center.adapters.claude_agents import AgentEntry
from command_center.bridge_json import BridgeError
from command_center.bridge_target import BridgeDeps
from command_center.models import LiveSession
from command_center.snapshot import PsRow

# --------------------------------------------------------------------------- tp#1790 -A
AGENT = "dev-1"


def _shell(command: str) -> str:
    """A Bash-tool shell argv running *command* (``'`` written as ``'\\''``)."""
    quoted = command.replace("'", "'\\''")
    return f"/bin/zsh -c source /x/shell-snapshots/snapshot-zsh-1.sh && eval '{quoted}' < /dev/null"


def _bg_launch(world: World, use_id: str, task_id: str, command: str) -> None:
    """A ``run_in_background`` Bash launch of *command* in the transcript (no notification)."""
    world.append(
        make_record(
            "assistant",
            f"a-{use_id}",
            message={
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": use_id,
                        "name": "Bash",
                        "input": {"command": command, "run_in_background": True},
                    }
                ],
                "stop_reason": "tool_use",
            },
        )
    )
    world.append(
        make_record(
            "user",
            f"u-{use_id}",
            message={
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": use_id, "content": "started"}],
            },
            toolUseResult={"backgroundTaskId": task_id},
        )
    )
    world.append(make_reply(f"r-{use_id}", "waiting for mail"))


def _staff_session(
    world: World, monkeypatch: pytest.MonkeyPatch, command: str, role: str = AGENT
) -> None:
    """An idle staff session bound to *role* holding one background shell running *command*."""
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: role)
    world.statuses = ["shell"]
    _bg_launch(world, "toolu_bell", "bell1", command)
    world.table[5003] = PsRow(PID, TTY, "S", _shell(command))


def _staff_refused(deps: BridgeDeps, reason: str, agent: str = AGENT) -> None:
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID, agent)
    assert err.value.code == reason, err.value.message
    assert err.value.data == {"session_id": SID, "result": "refused", "reason": reason}


def test_staff_close_without_flag_is_staff_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    refused(deps, "staff_bound")
    nothing_signalled(world)


@pytest.mark.parametrize("role", ["dev-2", None])
def test_staff_close_other_agent_is_staff_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    """``-A`` naming another agent than the binding (or a session bound to none) refuses."""
    world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: role)
    _staff_refused(deps, "staff_bound")
    nothing_signalled(world)


@pytest.mark.parametrize(
    "command",
    [
        f"staff wait -a {AGENT}",
        f"staff watch -a {AGENT}",
        f"cd /x && STAFF_HOME=/s ~/bin/staff.py wait --agent={AGENT} -t 0 2>&1 | tail -5",
        f"staff wait --agent {AGENT}",
    ],
)
def test_staff_close_doorbell_only_passes_every_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, command)
    probes: list[str] = []
    real = bridge_close._probe

    def _counting(*args: Any, **kwargs: Any) -> str:
        probes.append(real(*args, **kwargs))
        return probes[-1]

    monkeypatch.setattr(bridge_close, "_probe", _counting)
    data = bridge_close.run_close(deps, SID, AGENT)
    assert data["result"] == "closed"
    assert probes == ["", "", ""]  # the idle gate's and _close_live's two, all clear
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize(
    "command",
    [
        "staff wait -a dev-2",  # another agent's doorbell
        "staff wait",  # no explicit agent ($STAFF_AGENT): not provably this agent's
        f"staff wait -a {AGENT}; make test",  # a chained command is work
        f"echo staff wait -a {AGENT}",  # not anchored on the command word
        f"staff wait -a {AGENT} $(sleep 600)",  # a command substitution
        "sleep 600",  # any other shell
    ],
)
def test_staff_close_other_shell_is_background_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, command)
    _staff_refused(deps, "background_shell")
    nothing_signalled(world)


def test_staff_close_doorbell_plus_other_shell_is_background_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    world.table[5001] = PsRow(PID, TTY, "S", BG_SHELL)
    _staff_refused(deps, "background_shell")
    nothing_signalled(world)


def test_staff_close_second_probe_sees_new_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real shell appearing after the idle gate is caught by _close_live's probe."""
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    real = bridge_close._idle_gate

    def _gate(*args: Any) -> None:
        real(*args)
        world.table[5001] = PsRow(PID, TTY, "S", BG_SHELL)

    monkeypatch.setattr(bridge_close, "_idle_gate", _gate)
    _staff_refused(deps, "background_shell")
    nothing_signalled(world)


def test_staff_close_readopt_in_window_is_identity_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    roles = iter([AGENT])  # run_close's check reads AGENT, the re-read under the lock dev-2
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: next(roles, "dev-2"))
    _staff_refused(deps, "identity_changed")
    nothing_signalled(world)


def test_staff_close_binding_reread_under_tab_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-read sits inside the tab lock, after the revalidation, before the signal."""
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    order: list[str] = []
    real_lock = bridge_close.tab_lock
    real_check = bridge_close._check_binding
    real_revalidate = handoff_close._revalidate

    class _Lock:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __enter__(self) -> Any:
            order.append("lock")
            return self.inner.__enter__()

        def __exit__(self, *exc: Any) -> Any:
            order.append("unlock")
            return self.inner.__exit__(*exc)

    def _check(*args: Any) -> None:
        order.append("binding")
        real_check(*args)

    def _revalidate(*args: Any, **kwargs: Any) -> None:
        order.append("revalidate")
        real_revalidate(*args, **kwargs)

    real_tty = bridge_close._recheck_tty

    def _tty(*args: Any) -> None:
        order.append("tty")
        real_tty(*args)

    world.on_kill.append(lambda: order.append("kill"))
    monkeypatch.setattr(bridge_close, "tab_lock", lambda *a: _Lock(real_lock(*a)))
    monkeypatch.setattr(bridge_close, "_check_binding", _check)
    monkeypatch.setattr(bridge_close, "_recheck_tty", _tty)
    monkeypatch.setattr(handoff_close, "_revalidate", _revalidate)
    assert bridge_close.run_close(deps, SID, AGENT)["result"] == "closed"
    assert order == ["lock", "revalidate", "tty", "binding", "kill", "unlock"]


@pytest.mark.parametrize("moved", [False, True])
def test_staff_close_of_a_ghostty_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """``-A`` on a Ghostty session closes its bound terminal (``tab``); a pid whose tty
    moved after the bind refuses ``identity_changed`` under the tab lock — nothing bound,
    signalled or closed."""
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    ghostty_row()
    ghost = fake_ghostty(monkeypatch, world)
    if moved:
        real_lock = bridge_close.tab_lock

        def _lock(*args: Any) -> Any:
            world.table[PID] = PsRow(SHELL, "ttys099", "S+", "claude --resume x")
            return real_lock(*args)

        monkeypatch.setattr(bridge_close, "tab_lock", _lock)
        _staff_refused(deps, "identity_changed")
        nothing_signalled(world)
        assert not ghost.closes
        return
    data = bridge_close.run_close(deps, SID, AGENT)
    assert data["terminal"] == "tab" and data["close_debt"] is False
    assert ghost.closes == [(GID, f"/dev/{TTY}")] and not world.scripts
    assert world.killed == [(PID, signal.SIGTERM)]


def test_plain_close_adopt_in_window_is_staff_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1845: unbound at run_close's check, adopted by the under-lock re-read: refused."""
    world, deps = install(tmp_path, monkeypatch)
    reads: list[str | None] = []
    roles = iter([None])  # run_close's check reads no binding, the re-read under the lock dev-1

    def _role(_sid: str) -> str | None:
        reads.append(next(roles, "dev-1"))
        return reads[-1]

    monkeypatch.setattr(staffrole, "adopted_role", _role)
    refused(deps, "staff_bound")
    nothing_signalled(world)
    assert reads == [None, "dev-1"]


def test_plain_close_unbound_throughout_rereads_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    reads: list[str] = []
    monkeypatch.setattr(staffrole, "adopted_role", reads.append)  # None: unbound
    assert bridge_close.run_close(deps, SID)["result"] == "closed"
    assert reads == [SID, SID]  # the pre-lock check and the re-read under the tab lock
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("agent", ["", AGENT])
def test_binding_reread_that_raises_signals_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """An under-lock re-read that raises: the error propagates, the arm is retired, no signal.

    The same for a plain close and ``-A`` (``adopted_role`` itself never raises).
    """
    world, deps = install(tmp_path, monkeypatch)
    if agent:
        _staff_session(world, monkeypatch, f"staff wait -a {agent}")
    roles = iter([agent or None])

    def _role(_sid: str) -> str | None:
        try:
            return next(roles)
        except StopIteration:
            raise OSError("binding unreadable") from None

    monkeypatch.setattr(staffrole, "adopted_role", _role)
    with pytest.raises(OSError, match="binding unreadable"):
        bridge_close.run_close(deps, SID, agent)
    nothing_signalled(world)


def test_staff_close_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    monkeypatch.setattr(bridge_cli.bridge_target, "default_deps", lambda: deps)
    assert cli.main(["close", "-s", SID, "-A", "dev-2", "-j"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "staff_bound"
    assert not world.killed
    assert cli.main(["close", "-s", SID, "--staff-agent", AGENT, "-j"]) == 0
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is True and env["data"]["result"] == "closed"
    with pytest.raises(SystemExit) as done:
        cli.main(["close", "-h"])
    assert done.value.code == 0
    assert "--staff-agent" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("tail", "status"),
    [
        ("ended", "idle"),  # no open turn: a doorbell-only session is idle
        ("open", "busy"),  # an open turn
        ("unknown", "busy"),  # no transcript: unknown stays busy (fail closed)
    ],
)
def test_staff_close_sessions_json_shell_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str, status: str
) -> None:
    world, _deps = install(tmp_path, monkeypatch)
    if tail == "open":
        world.append(make_prompt("u2", "another one"))
    live = LiveSession(pid=PID, session_id=SID, cwd="/repo", raw_status="shell", alive=True)
    adapter = cli.ClaudeAdapter()
    if tail == "unknown":
        monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    turn = bridge_cli.shell_turn_active(adapter, live, "shell")
    assert bridge_cli.live_status(live, None, turn) == status
    entries = bridge_cli.collect_sessions(
        adapter=_OneLive(adapter, live),  # type: ignore[arg-type]
        panes_reader=lambda: [],
        ps_reader=lambda: world.table,
        account_label=lambda _d: "a",
        agents_reader=list,
    )
    assert [(e["status"], e["raw_status"]) for e in entries] == [(status, "shell")]


@pytest.mark.parametrize(
    ("tail", "status"),
    [
        ("ended", "idle"),  # only the doorbell waiter shell, no open turn
        ("open", "busy"),  # a real tool shell inside an open turn
        ("unknown", "busy"),  # no transcript: fail closed
    ],
)
def test_staff_close_sessions_json_cli_busy_over_registry_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str, status: str
) -> None:
    """The real pair (B7 canary): ``claude agents --json`` says busy, the registry shell."""
    world, _deps = install(tmp_path, monkeypatch)
    _staff_session(world, monkeypatch, f"staff wait -a {AGENT}")
    if tail == "open":
        world.append(make_prompt("u2", "another one"))
        world.table[5004] = PsRow(PID, TTY, "S", _shell("pytest -q"))
    live = LiveSession(pid=PID, session_id=SID, cwd="/repo", raw_status="shell", alive=True)
    agent = AgentEntry(config_dir="/acct", session_id=SID, kind="interactive", status="busy")
    adapter = cli.ClaudeAdapter()
    if tail == "unknown":
        monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    assert bridge_cli.live_raw_status(live, agent) == "shell"
    entries = bridge_cli.collect_sessions(
        adapter=_OneLive(adapter, live),  # type: ignore[arg-type]
        panes_reader=lambda: [],
        ps_reader=lambda: world.table,
        account_label=lambda _d: "a",
        agents_reader=lambda: [agent],
    )
    assert [(e["status"], e["raw_status"]) for e in entries] == [(status, "shell")]


@pytest.mark.parametrize(("cli_status", "status"), [("busy", "busy"), ("waiting", "waiting")])
def test_cli_status_wins_over_other_registry_words(cli_status: str, status: str) -> None:
    """Only a CLI ``busy`` over a registry ``shell`` defers to the registry."""
    live = LiveSession(pid=PID, session_id=SID, cwd="/repo", raw_status="idle", alive=True)
    agent = AgentEntry(config_dir="/acct", session_id=SID, kind="interactive", status=cli_status)
    assert bridge_cli.live_raw_status(live, agent) == cli_status
    assert bridge_cli.live_status(live, agent, False) == status
    shell = LiveSession(pid=PID, session_id=SID, cwd="/repo", raw_status="shell", alive=True)
    waiting = AgentEntry(config_dir="/acct", session_id=SID, kind="interactive", status="waiting")
    assert bridge_cli.live_raw_status(shell, waiting) == "waiting"


class _OneLive:
    """An adapter whose registry is *live* only (the real transcript lookup otherwise)."""

    def __init__(self, inner: Any, live: LiveSession) -> None:
        self.inner = inner
        self.live = live

    def discover(self) -> list[LiveSession]:
        return [self.live]

    def transcript_path(self, *args: Any, **kwargs: Any) -> Path | None:
        return self.inner.transcript_path(*args, **kwargs)
