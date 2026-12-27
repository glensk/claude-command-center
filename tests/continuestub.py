"""The faked ``ccc continue-session`` world shared by the ``test_continue_session*`` modules.

Its fixtures (``fixture_session``, ``harness``, ``world``) reach the tests through
``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import errno
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from inflightstub import PARENT, _ps_table

from command_center import cli, continue_session, handoff_doc
from command_center.adapters import claude as claude_adapter
from command_center.models import (
    AIM_SET_BY_USER,
    LiveSession,
)
from command_center.store import Store

SID = "sess-0001"


class _Adapter(claude_adapter.ClaudeAdapter):
    """The real adapter on fixture data: one live session, the fixture transcript."""

    transcript: Path | None = PARENT

    def discover(self) -> list[LiveSession]:
        return [
            LiveSession(pid=4242, session_id=SID, cwd="/repo", alive=True, config_dir="/cfg/work")
        ]

    def transcript_path(
        self, cwd: str, session_id: str, config_dir: str | None = None
    ) -> Path | None:
        del cwd, session_id, config_dir
        return self.transcript


@pytest.fixture(name="fixture_session")
def _fixture_session(monkeypatch: pytest.MonkeyPatch) -> _Adapter:
    adapter = _Adapter()
    monkeypatch.setattr(continue_session, "_adapter", lambda: adapter)
    monkeypatch.setattr(claude_adapter, "_children_map", _ps_table)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        store.set_aim(SID, "tp#1 shipped", set_by=AIM_SET_BY_USER)
        store.set_subgoals(SID, ["build", "test", "ship"])
        first = store.list_subgoals(SID)[0]
        store.set_subgoal_checked(first.id, True)
        store.update_fields(SID, no_codex=True, model="opus-5")
    return adapter


# ------------------------------------------------------------------------- start


def _handoff_text(**override: str) -> str:
    parts = ["# Handoff", ""]
    for title in handoff_doc.REQUIRED_SECTIONS:
        parts += [f"## {title}", "", override.get(title, f"text for {title}"), ""]
    return "\n".join(parts)


class _Harness:  # pylint: disable=too-many-instance-attributes  # + the fake clock
    """Two accounts, an inside-the-session caller, a clean transcript, a fake launcher."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: _Adapter):
        from scrubstub import stub_scrubber

        from command_center import accounts, config, terminal

        self.tmp = tmp_path
        self.adapter = adapter
        self.private, self.work = tmp_path / "private", tmp_path / "work"
        dirs = {"private": self.private, "work": self.work}
        monkeypatch.setattr(config, "claude_config_dirs", lambda: dirs)
        monkeypatch.setattr(config, "claude_account_email_map", dict)
        emails = {str(self.private): "p@example.org", str(self.work): "w@example.org"}
        monkeypatch.setattr(accounts, "account_email", lambda d: emails.get(str(d)))
        monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
        monkeypatch.setattr(accounts, "is_trusted", lambda *_a, **_k: True)
        monkeypatch.setattr(accounts, "env_config_dir", lambda: str(self.work))
        monkeypatch.setattr(terminal, "ps_table", dict)
        monkeypatch.setattr(claude_adapter, "_children_map", dict)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
        clean = tmp_path / "clean.jsonl"
        clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
        adapter.transcript = clean
        stub = stub_scrubber(tmp_path)
        original = handoff_doc.validate
        monkeypatch.setattr(
            handoff_doc,
            "validate",
            lambda raw, scrub_policy=None: original(raw, scrub_policy=stub.scrub_cmd),
        )
        from command_center import handoff_facts

        real_scrubber = handoff_facts.Scrubber
        monkeypatch.setattr(
            handoff_facts, "Scrubber", lambda policy=None: real_scrubber(policy or stub.scrub_cmd)
        )
        self.launches: list[str] = []
        self.launch_timeouts: list[float] = []  # each `_launch`'s AppleScript bound (B3a)
        self.gates: list[bool] = []  # each pinned launch's ``start-job --gate``
        self.launcher = "iterm_api"
        monkeypatch.delenv(terminal.LAUNCH_TIMEOUT_ENV, raising=False)  # the 30 s default
        monkeypatch.setattr(continue_session, "_launch", self._launch)
        monkeypatch.setattr(continue_session, "_launch_visible", self._launch_visible)
        self.accept_on_sleep = True
        self.clock = 0.0  # the fake monotonic clock: only ``_sleep`` advances it
        monkeypatch.setattr(continue_session, "_sleep", self._sleep)
        monkeypatch.setattr(continue_session, "_monotonic", lambda: self.clock)
        monkeypatch.delenv(continue_session.LATE_LAUNCH_ENV, raising=False)  # the 30 s default
        self.left_background = 0  # accept's QoS step (tp#1805): counted, never real here
        monkeypatch.setattr(continue_session, "leave_darwin_background", self._leave_background)
        self.file = tmp_path / "handoff.md"
        self.file.write_text(_handoff_text(), encoding="utf-8")
        # accept spawns the detached handoff closer (tp#1582): never a real ccc in a test
        self.spawned: list[list[str]] = []
        self.spawn_ok = True
        from command_center import spawn

        monkeypatch.setattr(spawn, "spawn_ccc", self._spawn)

    def _spawn(self, args: list[str], *, internal: bool = True) -> bool:
        del internal
        self.spawned.append(args)
        return self.spawn_ok

    def _launch(self, target: str, *, timeout: float) -> str:
        self.launches.append(target)
        self.launch_timeouts.append(timeout)
        return self.launcher

    def _launch_visible(
        self, target: str, *, timeout: float, backend: str, gate: bool = False
    ) -> str:
        """The pinned opener of ``launch`` (every ``launch`` pins a terminal app)."""
        del backend
        self.gates.append(gate)
        return self._launch(target, timeout=timeout)

    def _leave_background(self) -> None:
        self.left_background += 1

    def _sleep(self, _seconds: float) -> None:
        """The successor accepts while the source waits (what a real tab would do)."""
        self.clock += _seconds
        if not self.accept_on_sleep:
            return
        from command_center.transfer_store import ACCEPTED

        with Store() as store:
            active = store.active_transfer(SID)
            if active is not None:
                store.transition_transfer(active.transfer_id, ACCEPTED, 1)

    def start(self, *extra: str) -> int:
        return cli.main(
            ["continue-session", "start", "-A", "private", "-f", str(self.file), *extra]
        )


@pytest.fixture(name="harness")
def _harness(
    fixture_session: _Adapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _Harness:
    return _Harness(tmp_path, monkeypatch, fixture_session)


def _only_transfer() -> Any:
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        return transfer


def _archived(session_id: str) -> bool:
    with Store() as store:
        job = store.get(session_id)
        assert job is not None
        return bool(job.archived)


# ------------------------------------- successor liveness + one relaunch (tp#2172 D4/D5)


class _World:  # pylint: disable=too-many-instance-attributes  # the successor side of a wait
    """A fake wall clock tied to the harness clock, a fake registry for successors and a
    per-poll script standing in for the successor tabs (claim, register, write, accept)."""

    def __init__(
        self, harness: _Harness, adapter: _Adapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from command_center import models
        from command_center import store as store_module

        self.harness = harness
        self.adapter = adapter
        self.base = models.now_ms()
        self.registered: set[str] = set()
        self.transcripts: dict[str, Path] = {}
        self.polls: list[float] = []  # the harness clock at every sleep of the wait
        self.heartbeats: list[tuple[int, int, int]] = []  # (now, start_pid, heartbeat)
        self.script: Any = lambda world: None
        monkeypatch.setattr(continue_session, "_now_ms", self.now)
        monkeypatch.setattr(store_module, "now_ms", self.now)
        monkeypatch.setattr(continue_session, "_sleep", self.sleep)
        source = adapter.discover
        monkeypatch.setattr(adapter, "discover", lambda: source() + self._entries())
        self._source_transcript = adapter.transcript_path
        monkeypatch.setattr(adapter, "transcript_path", self._transcript)
        monkeypatch.delenv(continue_session.START_GRACE_ENV, raising=False)
        monkeypatch.delenv(continue_session.NO_ACCEPT_ENV, raising=False)

    def now(self) -> int:
        return self.base + int(self.harness.clock * 1000)

    def _entries(self) -> list[LiveSession]:
        return [
            LiveSession(pid=5000 + n, session_id=sid, cwd="/repo", alive=True)
            for n, sid in enumerate(sorted(self.registered))
        ]

    def _transcript(self, cwd: str, session_id: str, config_dir: str | None = None) -> Path | None:
        if session_id == SID:
            return self._source_transcript(cwd, session_id, config_dir)
        return self.transcripts.get(session_id)  # a successor: only once it has written one

    def sleep(self, seconds: float) -> None:
        active = self.active()
        if active is not None:
            self.heartbeats.append((self.now(), active.start_pid, active.start_heartbeat_at))
        self.polls.append(self.harness.clock)
        self.harness.clock += seconds
        self.script(self)

    _store: Store | None = None

    def active(self) -> Any:
        """The source's active transfer, read through one connection kept for the test.

        ``sleep`` reads it on every poll (hundreds per wait); a fresh ``Store()`` each
        time re-ran the whole schema script and column checks and dominated the runtime.
        A plain SELECT on the kept connection still sees every committed write."""
        from command_center import config

        if self._store is None or self._store.path != config.db_path():
            self.close()
            self._store = Store()
        return self._store.active_transfer(SID)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None

    @property
    def target(self) -> str:
        """The successor launched last."""
        return self.harness.launches[-1]

    def claim(self) -> None:
        """The successor's tab ran ``start-job``: its draft is claimed."""
        with Store() as store:
            store.claim_draft(self.target)

    def write(self, sid: str) -> None:
        """The successor's transcript grows (mtime on the fake clock)."""
        path = self.transcripts.setdefault(sid, self.harness.tmp / f"{sid}.jsonl")
        with path.open("a", encoding="utf-8") as handle:
            handle.write("{}\n")
        stamp = self.now() / 1000
        os.utime(path, (stamp, stamp))

    def write_prompt(self, sid: str, record: dict[str, Any] | None = None) -> None:
        """The successor's transcript gains a user record (a human prompt by default)."""
        path = self.transcripts.setdefault(sid, self.harness.tmp / f"{sid}.jsonl")
        record = record or {"type": "user", "message": {"role": "user", "content": "go"}}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        stamp = self.now() / 1000
        os.utime(path, (stamp, stamp))

    def start_up(self, *, prompted: bool = False) -> None:
        """Claim the newest successor, register it and give it a transcript (*prompted*:
        one holding its first, human prompt)."""
        self.claim()
        self.registered.add(self.target)
        self.write(self.target)
        if prompted:
            self.write_prompt(self.target)

    def accept(self) -> None:
        from command_center.transfer_store import ACCEPTED

        active = self.active()
        assert active is not None
        with Store() as store:
            store.transition_transfer(active.transfer_id, ACCEPTED, self.now())


@pytest.fixture(name="world")
def _world(
    harness: _Harness, fixture_session: _Adapter, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_World]:
    world = _World(harness, fixture_session, monkeypatch)
    yield world
    world.close()


def _transfers() -> list[Any]:
    """The source's transfers in launch order (opened_at is on the fake clock)."""
    with Store() as store:
        return sorted(store.transfers_of(SID), key=lambda t: (t.opened_at, t.created_at))


# ------------------------------------- a differing re-run self-heals (tp#2172 D6, C3)


def _first_opened(world: _World) -> Any:
    """A first ``start -w 0``: one ``opened`` transfer, its successor still a draft."""
    assert world.harness.start("-w", "0") == continue_session.EXIT_WAITING
    (first,) = _transfers()
    assert first.state == "opened"
    return first


def _accept_on_first_poll(w: _World) -> None:
    if w.active() is not None:
        w.accept()


def _claim_or_accept(w: _World) -> None:
    """A late tab claims its still-unlaunched draft; an opened successor accepts."""
    active = w.active()
    if active is not None and active.target_launched_at == 0:
        w.claim()
    elif active is not None and active.state == "opened":
        w.accept()


class _Clock:
    """A fake clock: ``_sleep`` advances it and lets a test mutate the transcript."""

    def __init__(self, harness: _Harness, grow_until: int) -> None:
        self.harness, self.grow_until, self.slept = harness, grow_until, 0
        self.transcript = harness.tmp / "clean.jsonl"

    def sleep(self, seconds: float) -> None:
        self.harness._sleep(seconds)
        self.slept += 1
        if self.slept <= self.grow_until:  # the transcript keeps changing: not still
            with self.transcript.open("a", encoding="utf-8") as handle:
                handle.write("{}\n")


def _outside(*extra: str) -> list[str]:
    """``start -X -s SID`` from a shell that is not the source session (tp#1722)."""
    return ["continue-session", "start", "--facts-only", "-A", "private", "-X", *extra]


# ------------------------------------- withdraw first on every FAILED path (tp#2449 D2, O1)


def _claim_inside_withdraw(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The successor's ``start-job`` claims the draft just before the withdraw's ``UPDATE``:
    the withdraw loses. Returns the withdraw results."""
    real = Store.withdraw_draft
    results: list[bool] = []

    def _claim_first(self: Store, session_id: str) -> bool:
        self.claim_draft(session_id)
        results.append(real(self, session_id))
        return results[-1]

    monkeypatch.setattr(Store, "withdraw_draft", _claim_first)
    return results


def _claim_after_never_started(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The successor claims its draft right AFTER the first ``dead:never-started`` verdict,
    before the abort runs. Returns the verdicts that triggered a claim."""
    real = continue_session.successor_state
    claimed: list[str] = []

    def _racing(store: Store, adapter: Any, transfer: Any, now: int, watch: Any = None) -> str:
        verdict = real(store, adapter, transfer, now, watch)
        never = continue_session.DEAD_PREFIX + continue_session.NEVER_STARTED
        if verdict == never and not claimed:
            world.claim()
            claimed.append(verdict)
        return verdict

    monkeypatch.setattr(continue_session, "successor_state", _racing)
    return claimed


# ------------------------------------------------- deferred transfer (tp#3247 B5a)

KEY = f"gen-1:{SID}"


def _defer(harness: _Harness, capsys: pytest.CaptureFixture[str], *extra: str) -> dict[str, Any]:
    """``start -L -K KEY -j`` from inside the live source: the stored transfer's JSON."""
    capsys.readouterr()
    assert harness.start("-L", "-K", KEY, "-j", *extra) == 0
    return dict(json.loads(capsys.readouterr().out))


def _authorize(transfer_id: str) -> None:
    with Store() as store:
        transfer = store.get_transfer(transfer_id)
        assert transfer is not None
        receipt = {
            "generation": "gen-1",
            "source_session": SID,
            "pid": 4242,
            "process_start": "Thu Dec 10 01:00:00 2026",
            "payload_digest": transfer.prompt_sha256,
        }
        assert store.authorize_transfer(transfer_id, "gen-1", receipt, 5) == ""


def _source_gone(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The source exited (the registry is empty), its transcript stands in its account and
    no target transcript exists yet."""
    monkeypatch.setattr(harness.adapter, "discover", list)
    harness.adapter.transcript = harness.tmp / "no-such-transcript.jsonl"
    source = _source_transcript(harness)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("{}\n", encoding="utf-8")


def _source_transcript(harness: _Harness) -> Path:
    """The source's transcript in its recorded account."""
    return harness.work / "projects" / "-repo" / f"{SID}.jsonl"


def _by_hand(monkeypatch: pytest.MonkeyPatch, tty: str = "foreground") -> None:
    """A plain shell of the user: no Claude session, no automation, and *tty* is
    ``foreground``, ``background`` or ``none`` (no controlling terminal)."""
    for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "AI_AUTOMATED"):
        monkeypatch.delenv(name, raising=False)
    real_open = os.open

    def _open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path != "/dev/tty":
            return real_open(path, flags, *args, **kwargs)
        if tty == "none":
            raise OSError(errno.ENXIO, "Device not configured")
        return real_open(os.devnull, os.O_RDONLY)

    monkeypatch.setattr(os, "open", _open)
    group = os.getpgrp() + (1 if tty == "background" else 0)
    monkeypatch.setattr(os, "tcgetpgrp", lambda _fd: group)


def _launch_cmd(transfer_id: str, *extra: str) -> int:
    return cli.main(["continue-session", "launch", transfer_id, *extra])


# ------------------------------------------------------------------ accept / status


def _opened_transfer(harness: _Harness) -> str:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    return transfer.transfer_id


def _arm_await(session_id: str) -> int:
    from command_center.await_store import SourceSpec

    with Store() as store:
        return store.arm_await(
            session_id,
            config_dir="/cfg/work",
            cwd="/repo",
            no_codex=False,
            prompt_template="got {event}",
            until_epoch=2_000_000_000,
            sources=[SourceSpec(kind="cmd", spec={"cmd": "true"})],
            now=1_800_000_000,
        )


def _group(gid: int) -> Any:
    with Store() as store:
        group = store.get_await_group(gid)
    assert group is not None
    return group


# ------------------------------------------------------------- abort (tp#2172 D3)


def _abort(*args: str) -> int:
    return cli.main(["continue-session", "abort", *args])


def _transfer(tid: str) -> Any:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer


def _target_row(tid: str) -> Any:
    with Store() as store:
        row = store.get(_transfer(tid).target_session)
    assert row is not None
    return row


def _model_file(**override: str) -> str:
    parts = ["# Handoff", ""]
    for title in handoff_doc.MODEL_SECTIONS:
        parts += [f"## {title}", "", override.get(title, f"mine: {title}"), ""]
    return "\n".join(parts)


def _as_successor(monkeypatch: pytest.MonkeyPatch, harness: _Harness, tid: str) -> str:
    from command_center import accounts

    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", transfer.target_session)
    monkeypatch.setattr(accounts, "env_config_dir", lambda: str(harness.private))
    return transfer.target_session


def _hooks(
    monkeypatch: pytest.MonkeyPatch,
    *hooks: list[str],
    window: int | None = None,
    timeout: int | None = None,
) -> None:
    from command_center import config

    cfg = config.Config(handoff_hooks=[list(h) for h in hooks])
    if window is not None:
        cfg.accept_hook_retry_sec = window
    if timeout is not None:
        cfg.accept_hook_timeout_sec = timeout
    monkeypatch.setattr(config, "load_config", lambda: cfg)


def _script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _counting_hook(tmp_path: Path, name: str, fail_runs: int) -> tuple[str, Path]:
    """A hook that exits 1 on its first *fail_runs* runs, then succeeds; its run counter."""
    counter = tmp_path / f"{name}.count"
    body = (
        f'n=$(cat {counter} 2>/dev/null || echo 0)\nn=$((n + 1))\necho "$n" > {counter}\n'
        f'if [ "$n" -le {fail_runs} ]; then echo "source is working" >&2; exit 1; fi\n'
        "echo '{\"ok\": true}'\n"
    )
    return _script(tmp_path, name, body), counter


def _runs(counter: Path) -> int:
    return int(counter.read_text(encoding="utf-8").strip()) if counter.exists() else 0


def _state(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.state


def _ok_hook(tmp_path: Path, log: Path) -> str:
    return _script(tmp_path, "ok.sh", f"echo ran >> {log}\necho '{{\"ok\": true}}'\n")


def _source_row() -> Any:
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    return row
