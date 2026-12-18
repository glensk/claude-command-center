"""``ccc continue-session`` (tp#1300): the read-only verbs on fixture transcripts."""

# pylint: disable=too-many-lines  # one module covers every continue-session verb

from __future__ import annotations

import argparse
import dataclasses
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from command_center import cli, continue_session, handoff_doc, inflight
from command_center.adapters import claude as claude_adapter
from command_center.models import (
    AIM_SET_BY_LAUNCH,
    AIM_SET_BY_TOOL,
    AIM_SET_BY_USER,
    LiveSession,
)
from command_center.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "inflight"
PARENT = FIXTURES / "proj" / "sess-0001.jsonl"
SID = "sess-0001"


def _ps_table() -> dict[int, list[tuple[int, str]]]:
    children: dict[int, list[tuple[int, str]]] = {}
    for line in (FIXTURES / "ps.txt").read_text(encoding="utf-8").splitlines():
        pid, ppid, command = line.split(None, 2)
        children.setdefault(int(ppid), []).append((int(pid), command))
    return children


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


@pytest.mark.usefixtures("fixture_session")
def test_state_json_reports_everything_the_handoff_needs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["continue-session", "state", "-s", SID, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["session_id"] == SID and data["cwd"] == "/repo"
    assert data["live_pid"] == 4242
    assert data["aim"] == "tp#1 shipped" and data["aim_rev"] == 1
    assert data["subgoals"] == {"unchecked": ["test", "ship"], "checked": ["build"]}
    # tp#2032: the source observed the retired opus-5; the handoff carries its successor.
    assert data["no_codex"] is True and data["model"] == "opus-5.5"
    assert data["active_transfer"] is None
    inv = data["inflight"]
    assert inv["clear"] is False
    kinds = {item["id"]: item["kind"] for item in inv["items"]}
    assert kinds["a1"] == inflight.KIND_SUBAGENT
    assert kinds["b1"] == inflight.KIND_SHELL
    assert kinds["k1"] == inflight.KIND_KEEPWARM


@pytest.mark.usefixtures("fixture_session")
def test_state_text_lists_items(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["continue-session", "state", "-s", SID]) == 0
    out = capsys.readouterr().out
    assert "in flight: NOT clear" in out
    assert "[ ] test" in out and "[x] build" in out
    assert "subagent  a1" in out


def test_template_prints_the_package_template(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["continue-session", "template"]) == 0
    assert capsys.readouterr().out == handoff_doc.template()


def test_drain_times_out_while_work_is_in_flight(
    fixture_session: _Adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    del fixture_session
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0", "-j"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["drained"] is False and data["reasons"]


def test_drain_returns_once_clear(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
    fixture_session.transcript = clean
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "5"]) == 0
    assert "in flight: clear" in capsys.readouterr().out


def test_drain_clears_a_stale_subagent_counter(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A counter left by a TaskStop-killed agent no longer vetoes; drain resets it."""
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
    fixture_session.transcript = clean
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    with Store() as store:
        store.bump_subagents(SID, 1)
        store.update_fields(SID, subagent_started_at=1)  # long ago
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0"]) == 0
    captured = capsys.readouterr()
    assert "in flight: clear" in captured.out
    assert "stale subagent counter (1) cleared" in captured.err
    with Store() as store:
        assert store.active_subagents(SID) == 0


def test_unreadable_transcript_never_drains(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fixture_session.transcript = tmp_path / "missing.jsonl"
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0"]) == 1


@pytest.mark.parametrize("verb", [[], ["state"], ["template"], ["drain"]])
def test_help_exits_zero(verb: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", *verb, "-h"])
    assert exc.value.code == 0
    assert "usage: ccc continue-session" in capsys.readouterr().out


# ------------------------------------------------------------------------- start


def _handoff_text(**override: str) -> str:
    parts = ["# Handoff", ""]
    for title in handoff_doc.REQUIRED_SECTIONS:
        parts += [f"## {title}", "", override.get(title, f"text for {title}"), ""]
    return "\n".join(parts)


class _Harness:  # pylint: disable=too-many-instance-attributes  # + the fake clock
    """Two accounts, an inside-the-session caller, a clean transcript, a fake launcher."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: _Adapter):
        from scrubstub import stub_scrubber  # pylint: disable=import-outside-toplevel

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
        from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

        real_scrubber = handoff_facts.Scrubber
        monkeypatch.setattr(
            handoff_facts, "Scrubber", lambda policy=None: real_scrubber(policy or stub.scrub_cmd)
        )
        self.launches: list[str] = []
        self.launch_timeouts: list[float] = []  # each `_launch`'s AppleScript bound (B3a)
        self.launcher = "iterm_api"
        monkeypatch.delenv(terminal.LAUNCH_TIMEOUT_ENV, raising=False)  # the 30 s default
        monkeypatch.setattr(continue_session, "_launch", self._launch)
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
        from command_center import spawn  # pylint: disable=import-outside-toplevel

        monkeypatch.setattr(spawn, "spawn_ccc", self._spawn)

    def _spawn(self, args: list[str], *, internal: bool = True) -> bool:
        del internal
        self.spawned.append(args)
        return self.spawn_ok

    def _launch(self, target: str, *, timeout: float) -> str:
        self.launches.append(target)
        self.launch_timeouts.append(timeout)
        return self.launcher

    def _leave_background(self) -> None:
        self.left_background += 1

    def _sleep(self, _seconds: float) -> None:
        """The successor accepts while the source waits (what a real tab would do)."""
        self.clock += _seconds
        if not self.accept_on_sleep:
            return
        from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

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


def test_start_hands_off_to_a_new_session_and_finalizes(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start() == 0
    out = capsys.readouterr()
    assert "finalized" in out.out and "Make no further tool calls" in out.out
    assert "account changes work → private" in out.err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        target = transfer.target_session
        assert harness.launches == [target] and target != SID
        assert transfer.state == "finalized" and transfer.launcher == "iterm_api"
        assert transfer.target_config_dir == str(harness.private)
        stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
        model = handoff_doc.parse_model_file(harness.file.read_bytes())
        assert transfer.facts_snapshot
        assert transfer.prompt_sha256 == handoff_doc.model_digest(model, transfer.facts_snapshot)
        assert "AIM (done-condition): tp#1 shipped" in stored
        assert oct(Path(transfer.handoff_path).stat().st_mode & 0o777) == "0o600"
        job = store.get(target)
        assert job is not None and job.draft and job.no_codex
        assert job.config_dir == str(harness.private)
        # tp#2032: a predecessor on the retired opus-5 never hands it to its successor.
        assert job.aim == "tp#1 shipped" and job.llm_overseer == "opus-5.5"
        assert job.llm_exec == "opus-5.5"
        assert job.handed_off_from == SID
        assert (job.prompt or "").startswith("[handoff] You take over")
        assert f"ccc continue-session accept {transfer.transfer_id}" in (job.prompt or "")
        assert (job.prompt or "").endswith(stored.strip())
        assert [g.text for g in store.list_subgoals(target)] == ["test", "ship"]
        source = store.get(SID)
        assert source is not None
        assert source.aim == "tp#1 shipped"  # finalize never rewrites the source AIM
        assert source.handed_off_to == target and source.status == "handed_off"
        assert source.close_requested_at > 0 and not source.done


def test_dry_run_uses_session_id_never_resume(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-n", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert "--session-id" in data["argv"] and "--resume" not in data["argv"]
    assert data["stdin"].startswith("[handoff]")
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []
    from command_center import config  # pylint: disable=import-outside-toplevel

    assert not (config.app_home() / "handoffs").exists()  # a dry run writes nothing


def test_prompt_argv_successor_launch_feeds_the_handover_on_stdin(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1681 L24: the relay successor's tab runs `ccc start-job`, whose exec carries the
    handover on claude's stdin — never in argv, where `ps` would show it for its life."""
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.draft and (job.prompt or "").startswith("[handoff]")
    monkeypatch.setenv("CCC_INTERNAL", "1")  # no detached ccc spawn
    monkeypatch.setattr(cli, "_start_job_trust_refusal", lambda *_a, **_k: "")
    seen: dict[str, Any] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        size = os.fstat(0).st_size
        seen["argv"] = list(argv)
        seen["stdin"] = os.pread(0, size + 1, 0).decode("utf-8") if size else ""
        raise SystemExit(0)

    monkeypatch.setattr(cli.os, "execvp", _capture)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=target))
    assert "--session-id" in seen["argv"] and "--" not in seen["argv"]
    assert not any("[handoff]" in part for part in seen["argv"])
    assert "[handoff]" in seen["stdin"]


def test_prompt_argv_dry_run_shows_the_prompt_as_stdin(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-n", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert "--" not in data["argv"] and not any("[handoff]" in p for p in data["argv"])
    assert data["stdin"].startswith("[handoff]")


def test_launcher_failure_leaves_the_source_untouched(harness: _Harness) -> None:
    harness.launcher = ""
    assert harness.start() == 1
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        assert transfer.state == "failed" and transfer.failure.startswith("launch:")
        source = store.get(SID)
        assert source is not None
        assert source.aim == "tp#1 shipped" and not source.handed_off_to
        assert not source.close_requested_at
        job = store.get(transfer.target_session)
        assert job is not None and job.archived


# ------------------------------------------------- late launch (tp#2449 D1/D2)


def _claim_active_target() -> str:
    """The successor's late tab runs ``start-job``: it claims the active transfer's draft."""
    with Store() as store:
        active = store.active_transfer(SID)
        assert active is not None
        assert store.claim_draft(active.target_session)
        return active.transfer_id


def _grace_states(harness: _Harness, monkeypatch: pytest.MonkeyPatch, claim_at: int) -> list[str]:
    """Wrap the harness ``_sleep``: record the active transfer's state at every sleep and
    claim its draft on sleep number *claim_at* (1-based; 0 = never). A sleep taken while the
    transfer is still ``prepared`` is a grace sleep (the accept wait runs on ``opened``)."""
    states: list[str] = []
    inner = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        with Store() as store:
            active = store.active_transfer(SID)
        states.append(active.state if active is not None else "")
        if len(states) == claim_at:
            _claim_active_target()
        inner(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    del harness
    return states


def _only_transfer() -> Any:
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        return transfer


def _archived(session_id: str) -> bool:
    with Store() as store:
        job = store.get(session_id)
        assert job is not None
        return bool(job.archived)


def test_late_launch_claim_on_first_grace_poll_opens_and_finalizes(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(a) the ladder said "" but the tab claimed the draft during the grace: launched."""
    harness.launcher = ""
    states = _grace_states(harness, monkeypatch, claim_at=1)
    assert harness.start() == 0
    assert states[0] == "prepared" and states.count("prepared") == 1  # one grace sleep
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert transfer.target_launched_at > 0 and not _archived(transfer.target_session)
    out = capsys.readouterr()
    assert "claimed its draft" in out.err and "launcher: unconfirmed" in out.err
    assert "(unconfirmed); waiting for it to accept" in out.out and "finalized:" in out.out
    assert "could not open a terminal tab" not in out.err


def test_late_launch_already_claimed_when_the_launcher_returns(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(b) the draft is claimed before ``_launch`` returns "": no grace sleep at all."""

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        _claim_active_target()
        return ""

    monkeypatch.setattr(continue_session, "_launch", _launch)
    states = _grace_states(harness, monkeypatch, claim_at=0)
    assert harness.start() == 0
    assert "prepared" not in states  # zero grace sleeps
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert not _archived(transfer.target_session)
    assert "(unconfirmed); waiting for it to accept" in capsys.readouterr().out


@pytest.mark.parametrize(("wait", "waited"), [((), 30.0), (("-w", "10"), 10.0)])
def test_late_launch_never_claimed_fails_after_the_grace(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    wait: tuple[str, ...],
    waited: float,
) -> None:
    """(c) never claimed: FAILED + archived after the grace, which never outlasts ``-w``."""
    harness.launcher = ""
    assert harness.start(*wait) == 1
    assert harness.clock == waited  # the grace, bounded by the accept window
    assert continue_session.LATE_LAUNCH_GRACE_S == 30
    transfer = _only_transfer()
    assert transfer.state == "failed" and transfer.failure == "launch: no terminal tab"
    assert not transfer.launcher
    assert _archived(transfer.target_session)
    err = capsys.readouterr().err
    assert "could not open a terminal tab" in err and "claimed its draft" not in err


@pytest.mark.parametrize(
    ("wait", "env", "bound"),
    [((), None, 30.0), (("-w", "10"), None, 10.0), ((), "45", 45.0), (("-w", "20"), "45", 20.0)],
)
def test_launch_timeout_is_clamped_to_the_accept_wait(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    wait: tuple[str, ...],
    env: str | None,
    bound: float,
) -> None:
    """B3a: the AppleScript launch bound is 30 s (or ``CCC_LAUNCH_TIMEOUT_S``), never more
    than the ``-w`` accept window left, so launch + late-launch grace stay inside it."""
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    if env is not None:
        monkeypatch.setenv(terminal.LAUNCH_TIMEOUT_ENV, env)
    assert harness.start(*wait) == 0
    assert harness.launch_timeouts == [bound]


def test_launch_timeout_clamp_never_drops_below_one_second() -> None:
    """A deadline already passed still hands the launch a positive bound (≥ 1 s)."""
    assert continue_session._launch_timeout(continue_session._monotonic() - 5) == 1.0


def test_late_launch_claim_between_last_poll_and_withdraw_opens(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d) the claim lands after the grace's last poll: the withdraw loses, not FAILED."""
    real = Store.withdraw_draft
    withdrawn: list[bool] = []

    def _claim_first(self: Store, session_id: str) -> bool:
        assert self.claim_draft(session_id)
        withdrawn.append(real(self, session_id))
        return withdrawn[-1]

    monkeypatch.setattr(Store, "withdraw_draft", _claim_first)
    harness.launcher = ""
    harness.accept_on_sleep = False
    assert harness.start("-w", "4") == continue_session.EXIT_WAITING
    assert withdrawn == [False]
    transfer = _only_transfer()
    assert transfer.state == "opened" and transfer.launcher == "unconfirmed"
    assert not _archived(transfer.target_session)


def test_late_launch_zero_grace_checks_once_without_sleeping(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e) ``CCC_RELAY_LATE_LAUNCH_S=0``: one store check, no sleep: today's behaviour."""
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    polls: list[str] = []  # every grace poll refreshes the start heartbeat first
    real = Store.heartbeat_transfer

    def _counted(self: Store, transfer_id: str, pid: int, now: int) -> bool:
        polls.append(transfer_id)
        return real(self, transfer_id, pid, now)

    monkeypatch.setattr(Store, "heartbeat_transfer", _counted)
    harness.launcher = ""
    assert harness.start() == 1
    assert harness.clock == 0.0 and len(polls) == 1
    transfer = _only_transfer()
    assert transfer.state == "failed" and _archived(transfer.target_session)


def test_late_launch_shared_cancel_only_when_the_withdraw_won(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared store on: a won withdraw cancels the op; a lost one (claimed) never does."""
    cancels: list[str] = []
    monkeypatch.setattr(continue_session, "_shared_on", lambda: True)
    monkeypatch.setattr(continue_session, "_reserve_before_launch", lambda *_a: None)

    def _cancel(_store: Store, tid: str) -> None:
        cancels.append(tid)

    monkeypatch.setattr(continue_session, "_shared_cancel", _cancel)
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    harness.launcher = ""
    assert harness.start() == 1
    failed = _only_transfer()
    assert failed.state == "failed" and cancels == [failed.transfer_id]

    real = Store.withdraw_draft

    def _claim_first(self: Store, session_id: str) -> bool:
        self.claim_draft(session_id)
        return real(self, session_id)

    monkeypatch.setattr(Store, "withdraw_draft", _claim_first)
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    opened = next(t for t in _transfers() if t.state == "opened")
    assert opened.launcher == "unconfirmed" and cancels == [failed.transfer_id]


def _launch_script(harness: _Harness, launchers: list[str]) -> Any:
    """A ``_launch`` returning *launchers* in turn (the last one repeats)."""

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        return launchers[min(len(harness.launches), len(launchers)) - 1]

    return _launch


def test_late_launch_relaunch_claimed_in_the_grace_finalizes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f) the relaunch after a dead first successor gets the same grace."""
    monkeypatch.setattr(
        continue_session, "_launch", _launch_script(world.harness, ["iterm_api", ""])
    )

    def script(w: _World) -> None:
        if len(w.harness.launches) < 2:
            return  # the first successor never starts: dead:never-started
        active = w.active()
        if active is not None and active.target_launched_at == 0:
            w.claim()  # the second tab is late, but it claims its draft
        elif active is not None and active.state == "opened":
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    first, second = _transfers()
    assert first.state == "failed" and first.failure == "aborted: successor dead: never-started"
    assert second.state == "finalized" and second.launcher == "unconfirmed"
    assert not _archived(second.target_session)


def test_late_launch_relaunch_never_claimed_fails_and_withdraws(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f) the relaunch's "" with no claim: the second transfer fails like a first launch."""
    monkeypatch.setattr(
        continue_session, "_launch", _launch_script(world.harness, ["iterm_api", ""])
    )
    assert world.harness.start() == 1
    by_target = {t.target_session: t for t in _transfers()}
    first, second = (by_target[target] for target in world.harness.launches)
    assert first.failure == "aborted: successor dead: never-started"
    assert second.state == "failed" and second.failure == "launch: no terminal tab"
    assert world.harness.clock >= continue_session.LAUNCH_GRACE_S + 30  # + the late grace
    assert _archived(second.target_session)


def test_late_launch_real_accept_in_the_grace_finalizes(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(g) debate O6: the late tab claims AND accepts (the real PREPARED → OPENED → ACCEPTED
    CAS) during the grace; ``start`` finalizes it and prints no "opened" line."""
    harness.launcher = ""
    harness.accept_on_sleep = False
    inner = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        with Store() as store:
            active = store.active_transfer(SID)
            if active is not None and active.state == "prepared":
                assert store.claim_draft(active.target_session)
                assert store.accept_transfer(active.transfer_id, 1) is not None
        inner(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    assert harness.start() == 0
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert transfer.opened_at and transfer.accepted_at and transfer.finalized_at
    assert not _archived(transfer.target_session)
    out = capsys.readouterr().out
    assert "opened:" not in out and "finalized:" in out


def test_late_launch_opened_rerun_never_withdraws(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(h) debate O2: an OPENED re-run whose relaunch returns "" leaves the draft alone."""
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    withdraws: list[str] = []

    def _withdraw(_self: Store, sid: str) -> bool:
        withdraws.append(sid)
        return True

    monkeypatch.setattr(Store, "withdraw_draft", _withdraw)
    harness.launcher = ""
    assert harness.start() == 1
    assert harness.clock == continue_session.LATE_LAUNCH_GRACE_S
    assert not withdraws
    transfer = _only_transfer()
    assert transfer.state == "opened" and transfer.launcher == "iterm_api"
    with Store() as store:
        job = store.get(transfer.target_session)
    assert job is not None and job.draft and not job.archived
    assert harness.launches == [transfer.target_session] * 2


def test_timeout_leaves_both_open_and_a_retry_reuses_the_transfer(harness: _Harness) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        assert first.state == "opened"
        source = store.get(SID)
        assert source is not None and not source.handed_off_to
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        (again,) = store.transfers_of(SID)
        assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert harness.launches == [first.target_session] * 2  # still a draft: relaunched


def test_retry_with_a_different_handoff_names_the_field(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING  # tp#2172 D6: no refusal
    assert "ignored from this call: handoff text" in capsys.readouterr().err


def test_rerun_after_acceptance_finalizes(harness: _Harness) -> None:
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        store.transition_transfer(transfer.transfer_id, ACCEPTED, 1)
    assert harness.start("-w", "0") == 0
    with Store() as store:
        assert store.transfers_of(SID)[0].state == "finalized"
    assert len(harness.launches) == 1


def _model_file(**override: str) -> str:
    parts = ["# Handoff", ""]
    for title in handoff_doc.MODEL_SECTIONS:
        parts += [f"## {title}", "", override.get(title, f"mine: {title}"), ""]
    return "\n".join(parts)


def test_start_composes_a_three_section_model_part_with_the_facts(
    harness: _Harness,
) -> None:
    harness.file.write_text(_model_file(), encoding="utf-8")
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
        job = store.get(transfer.target_session)
    assert job is not None and job.lean_start  # tp#1681 L7w: lean_start successor
    found = handoff_doc.sections(stored)
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    assert "[ ] sub-goal: test" in found["goal and done-condition"]
    assert found["first steps"] == "mine: First steps"
    assert "predecessor transcript" in found["current state"].lower()
    assert transfer.facts_snapshot
    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

    path = handoff_facts.facts_dir(SID) / f"{transfer.facts_snapshot[:12]}.json"
    assert path.exists() and oct(path.stat().st_mode & 0o777) == "0o600"
    assert job is not None and f"continue-session facts {SID}" in (job.prompt or "")
    assert "Decide before restarting" in (job.prompt or "")


FIXTURE_4901 = Path(__file__).parent / "fixtures" / "model_part_4901.md"


def _model_bodies_in(stored: str, kept: str) -> int:
    """The chars of *kept*'s model bodies, each found as the END of its section in *stored*
    (code facts come first in a section)."""
    found, part = handoff_doc.sections(stored), handoff_doc.parse_model_file(kept)
    assert part.ok, part.errors
    for title, body in part.sections.items():
        assert found[" ".join(title.lower().split())].endswith(body), title
    return sum(len(body) for body in part.sections.values())


def test_start_overlong_model_part_cut_with_sidecar(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2172 D1: a 4,901-char part is cut to the cap, never refused; the full text is a
    0600 sidecar next to the handoff and the successor's preamble names it."""
    raw = FIXTURE_4901.read_text(encoding="utf-8")
    assert handoff_doc.model_chars(raw) == 4901
    harness.file.write_text(raw, encoding="utf-8")
    assert harness.start() == 0
    err = capsys.readouterr().err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        job = store.get(transfer.target_session)
    stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
    kept, full = handoff_doc.fit_model_part(raw)
    assert full == raw and _model_bodies_in(stored, kept) <= handoff_doc.MODEL_MAX_CHARS
    assert handoff_doc.CONTINUED in stored
    sidecar = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.model-full.md")
    assert sidecar.read_text(encoding="utf-8") == raw
    assert oct(sidecar.stat().st_mode & 0o777) == "0o600"
    assert f"note: model part 4901 chars, cut to 2500; full text in {sidecar}" in err
    prompt = " ".join(((job and job.prompt) or "").split())
    assert f"its full text is at {sidecar}" in prompt and "ends with `continued`" in prompt
    model = handoff_doc.parse_model_file(raw)
    assert transfer.prompt_sha256 == handoff_doc.model_digest(model, transfer.facts_snapshot)


def test_start_overlong_identical_rerun_reuses_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """Objection 4: the digest is the UNCUT part's, so the same over-long file twice is ONE
    transfer (the retry match), never a "differs" note or a second transfer."""
    harness.file.write_text(FIXTURE_4901.read_text(encoding="utf-8"), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
    stored = Path(first.handoff_path).read_bytes()
    capsys.readouterr()
    harness.accept_on_sleep = True
    assert harness.start() == 0
    err = capsys.readouterr().err
    with Store() as store:
        (again,) = store.transfers_of(SID)
    assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert again.prompt_sha256 == first.prompt_sha256
    assert "ignored from this call" not in err and "with different" not in err
    assert Path(first.handoff_path).read_bytes() == stored


def test_start_short_model_part_byte_identical(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """A part at most the cap is composed exactly as before tp#2172: no sidecar, no note, the
    document is the plain compose of the uncut part."""
    room = handoff_doc.MODEL_MAX_CHARS - len("mine: Current state") - len("mine: First steps")
    harness.file.write_text(
        _model_file(**{"Decisions and constraints": "d" * room}), encoding="utf-8"
    )
    kept, full = handoff_doc.fit_model_part(harness.file.read_bytes())
    assert full == "" and kept == harness.file.read_text(encoding="utf-8")
    assert harness.start() == 0
    assert "cut to" not in capsys.readouterr().err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        job = store.get(transfer.target_session)
    stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
    assert not list(Path(transfer.handoff_path).parent.glob("*.model-full.md"))
    assert handoff_doc.CONTINUED not in stored
    assert "model part below was cut" not in ((job and job.prompt) or "")
    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

    snap = json.loads(
        (handoff_facts.facts_dir(SID) / f"{transfer.facts_snapshot[:12]}.json").read_text(
            encoding="utf-8"
        )
    )
    model = handoff_doc.parse_model_file(harness.file.read_bytes())
    composed = handoff_doc.compose_checked(model, snap, ref=SID, model_path="<unused>")[1]
    assert stored == composed.text


def test_an_eleven_kb_model_part_is_cut_not_refused(harness: _Harness) -> None:
    """Over the 10 KB byte cap too: the cut part passes, the digest is the full text's."""
    harness.file.write_text(_model_file(**{"Current state": "y" * 11000}), encoding="utf-8")
    assert harness.start() == 0
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    sidecar = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.model-full.md")
    assert len(sidecar.read_text(encoding="utf-8")) > 11000


def test_exit_model_too_long_never_returned() -> None:
    """tp#2172 D1: no code path returns EXIT_MODEL_TOO_LONG (kept as a constant only)."""
    import ast  # pylint: disable=import-outside-toplevel

    tree = ast.parse(Path(continue_session.__file__).read_text(encoding="utf-8"))
    returned = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Name)
        and node.value.id == "EXIT_MODEL_TOO_LONG"
    ]
    assert returned == []
    assert continue_session.EXIT_MODEL_TOO_LONG == 2
    assert not hasattr(continue_session, "ModelPartTooLong")


def test_handoff_cap_allows_a_part_at_the_cap(harness: _Harness) -> None:
    room = handoff_doc.MODEL_MAX_CHARS - len("mine: Current state") - len("mine: First steps")
    harness.file.write_text(
        _model_file(**{"Decisions and constraints": "d" * room}), encoding="utf-8"
    )
    assert harness.start() == 0


def test_handoff_cap_never_refuses_the_identical_rerun_of_a_stored_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer stored before the cap (or under a higher one) keeps its exit-3 retry."""
    harness.file.write_text(_model_file(**{"Current state": "s" * 3000}), encoding="utf-8")
    monkeypatch.setattr(handoff_doc, "MODEL_MAX_CHARS", 10_000)
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    monkeypatch.setattr(handoff_doc, "MODEL_MAX_CHARS", 2500)
    harness.accept_on_sleep = True
    assert harness.start() == 0


def test_handoff_cap_counts_no_template_comments() -> None:
    assert (
        handoff_doc.model_chars_error("<!-- " + "c" * 9000 + " -->\n## First steps\n\nok\n") == ""
    )


def test_preamble_keys_point_to_keyed_facts_only() -> None:
    """tp#1681 L3c: keyed facts pointers, no unkeyed ``facts -j``, no re-claim instruction."""
    transfer = type(
        "T", (), {"source_session": "src-1", "transfer_id": "t9", "handoff_path": "/h.md"}
    )()
    flat = " ".join(continue_session.preamble(transfer, "work", "/t.jsonl").split())
    assert "ccc continue-session facts src-1 -k <key>" in flat
    assert "facts src-1 -j" not in flat and " -j" not in flat
    assert "claim" not in flat.lower()
    assert "ccc continue-session accept t9" in flat


def test_preamble_carries_the_auto_accept_gate() -> None:
    """tp#2326 D1/D2: the hook accepts only a prompt with the head and ``transfer <id>``."""
    from command_center import hooks  # pylint: disable=import-outside-toplevel

    assert continue_session.HANDOFF_PROMPT_HEAD == hooks.HANDOFF_PROMPT_HEAD
    transfer = type(
        "T", (), {"source_session": "src-1", "transfer_id": "t9", "handoff_path": "/h.md"}
    )()
    text = continue_session.preamble(transfer, "work", "")
    assert text.startswith(hooks.HANDOFF_PROMPT_HEAD + "src-1 ")
    assert "transfer t9" in text
    assert "launch profile" not in text and "(account work), transfer t9." in text
    flat = " ".join(text.split())
    head = continue_session.AUTO_ACCEPT_HEAD.format(transfer="t9")
    assert f"FIRST, unless a ccc hook note on this prompt reads `{head}`" in flat


def test_preamble_names_the_launch_profile_only_when_set() -> None:
    def _transfer(profile: str) -> Any:
        return type(
            "T",
            (),
            {
                "source_session": "src-1",
                "transfer_id": "t9",
                "handoff_path": "/h.md",
                "launch_profile": profile,
            },
        )()

    named = continue_session.preamble(_transfer("route"), "work", "")
    assert "(account work, launch profile route), transfer t9." in named
    bare = continue_session.preamble(_transfer(""), "work", "")
    assert "launch profile" not in bare and "(account work), transfer t9." in bare


def test_waiting_then_a_ledger_change_then_the_same_start_reuses_the_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

    harness.file.write_text(_model_file(), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        stored = Path(first.handoff_path).read_text(encoding="utf-8")
    assert first.facts_snapshot

    def _no_recollection(*_a: object, **_k: object) -> None:
        raise AssertionError("a retry must reuse the stored snapshot, not collect again")

    monkeypatch.setattr(handoff_facts, "collect", _no_recollection)
    with Store() as store:  # the ledger moves on: sub-goals and AIM facts differ now
        store.set_subgoals(SID, ["something else"])
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        (again,) = store.transfers_of(SID)
    assert again.transfer_id == first.transfer_id and again.state == "finalized"
    assert again.facts_snapshot == first.facts_snapshot
    assert Path(again.handoff_path).read_text(encoding="utf-8") == stored


def test_a_retry_with_another_model_file_still_names_the_digest(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.file.write_text(_model_file(), encoding="utf-8")
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    harness.file.write_text(_model_file(**{"First steps": "different"}), encoding="utf-8")
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING  # tp#2172 D6: no refusal
    assert "ignored from this call: handoff text" in capsys.readouterr().err


def test_a_transfer_from_before_snapshots_keeps_the_whole_document_path(
    harness: _Harness,
) -> None:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (first,) = store.transfers_of(SID)
        store.conn.execute(
            "UPDATE transfers SET facts_snapshot = NULL, prompt_sha256 = ?",
            (handoff_doc.validate(harness.file.read_bytes()).sha256,),
        )
        store.conn.commit()
    harness.accept_on_sleep = True
    assert harness.start() == 0
    with Store() as store:
        assert store.transfers_of(SID)[0].transfer_id == first.transfer_id


def test_start_refuses_from_another_shell(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del harness
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    assert cli.main(["continue-session", "start", "-A", "private", "-f", "x", "-s", SID]) == 1
    assert capsys.readouterr().err


def test_start_refuses_while_work_is_in_flight(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(harness_adapter, _Adapter)
    harness_adapter.transcript = PARENT
    assert harness.start() == 1
    assert "work is still in flight" in capsys.readouterr().err
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_drain_with_work_in_flight_exits_1_and_creates_no_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(harness_adapter, _Adapter)
    harness_adapter.transcript = PARENT
    assert harness.start("-D", "0") == 1
    out = capsys.readouterr()
    assert "in flight: NOT clear" in out.out and "subagent  a1" in out.out
    assert "work is still in flight after 0s — no transfer started" in out.err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_drain_clear_proceeds_and_says_the_accept_wait(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-D", "5") == 0
    out = capsys.readouterr()
    assert "finalized" in out.out and "in flight" not in out.out
    assert "accept wait: 420s (effective -w)" in out.err
    with Store() as store:
        assert store.transfers_of(SID)[0].state == "finalized"


@pytest.mark.parametrize(
    ("wait", "drain", "timeouts", "expected"),
    [
        (420, 0, [], 420),  # 540 - 0 - 0 - 30 = 510: untouched
        (420, 30, [15.0, 6.0], 420),  # 459: untouched
        (420, 60, [120.0, 120.0], 210),  # 540 - 60 - 240 - 30
        (420, 60, [120.0, 120.0, 120.0], 120),  # 90 → the 120 s floor
        (500, 30, [25.5], 454),  # 454.5 → whole seconds
        (60, 0, [], 60),  # an explicit smaller -w is kept, even below the floor
        (0, 60, [120.0] * 4, 0),
    ],
)
def test_effective_wait_clamps_to_the_tool_cap(
    wait: int, drain: int, timeouts: list[float], expected: int
) -> None:
    assert continue_session.effective_wait(wait, drain, timeouts) == expected


def test_start_clamps_the_accept_wait_by_the_provider_timeouts(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys  # pylint: disable=import-outside-toplevel

    from command_center import config  # pylint: disable=import-outside-toplevel

    quiet = [sys.executable, "-c", 'print(\'{"version": 1, "facts": []}\')']
    specs: list[dict[str, object]] = [
        {"argv": quiet, "name": "a", "timeout_s": 120, "optional": True},
        {"argv": quiet, "name": "b", "timeout_s": 100, "optional": True},
    ]
    cfg = config.Config(handoff_facts=specs)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    assert harness.start("-D", "40") == 0
    assert "accept wait: 250s (effective -w)" in capsys.readouterr().err  # 540-40-220-30


@pytest.mark.parametrize("value", ["61", "-1", "x"])
def test_start_drain_out_of_range_is_a_usage_error(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-A", "private", "-D", value])
    assert exc.value.code == 2
    assert "-D/--drain" in capsys.readouterr().err


def test_start_help_lists_drain(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-D, --drain SECONDS" in out or "-D SECONDS, --drain SECONDS" in out
    assert "timeout 600000" in out


def test_start_refuses_an_invalid_handoff(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    harness.file.write_text("# nothing\n", encoding="utf-8")
    assert harness.start() == 1
    assert "missing section" in capsys.readouterr().err
    assert harness.launches == []


# ------------------------------------------------------------------ accept / status


def _opened_transfer(harness: _Harness) -> str:
    harness.accept_on_sleep = False
    assert harness.start("-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    return transfer.transfer_id


def _as_successor(monkeypatch: pytest.MonkeyPatch, harness: _Harness, tid: str) -> str:
    from command_center import accounts  # pylint: disable=import-outside-toplevel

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
    from command_center import config  # pylint: disable=import-outside-toplevel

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


def _state(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.state


def test_accept_runs_hooks_with_placeholders_then_accepts(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "argv.log"
    hook = _script(
        tmp_path,
        "hook.sh",
        f'echo "$@" > {log}\necho \'{{"ok": true, "items": [], "next_steps": ["tp show 1"]}}\'\n',
    )
    _hooks(monkeypatch, [hook, "-S", "{old}", "--to", "{new}", "{label}", "{transfer}"])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert log.read_text(encoding="utf-8").split() == ["-S", SID, "--to", new, "private", tid]
    assert "next: tp show 1" in capsys.readouterr().out
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0  # duplicate: idempotent
    assert _state(tid) == "finalized"


def test_accept_carries_the_lineages_first_aim_as_the_anchor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1553: the successor's history starts with the source's FIRST AIM, its current
    AIM stays the handed-over one, and a second accept adds no duplicate row."""
    with Store() as store:
        store.set_aim(SID, "build B2: tp#1", set_by=AIM_SET_BY_USER)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with Store() as store:
        assert [r.aim for r in store.list_aim_history(new)] == ["build B2: tp#1"]
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        assert [r.aim for r in store.list_aim_history(new)] == ["tp#1 shipped", "build B2: tp#1"]
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == "build B2: tp#1" and successor.first_aim == "tp#1 shipped"


def test_accept_records_the_sources_thread_on_the_successor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1989: accept copies the thread id (the source's root) onto the successor; the
    draft carries none before accept, and a second accept changes nothing."""
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with Store() as store:
        draft = store.get(new)
        assert draft is not None and draft.thread_id is None
        store.update_fields(SID, thread_id="root-0")  # the source is itself a successor
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        successor = store.get(new)
        assert successor is not None and successor.thread_id == "root-0"
        assert store.thread_of(new) == "root-0"


def test_a_duplicate_accept_records_the_thread_a_crash_skipped(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
        draft = store.get(new)
        assert draft is not None and draft.thread_id is None
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        successor = store.get(new)
        assert successor is not None and successor.thread_id == SID


def test_a_duplicate_accept_carries_the_anchor_a_crash_skipped_and_never_reconciles(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1991: a crash right after the accepted CAS skipped ``carry_first_aim``; the
    duplicate accept re-runs it (once), but never ``_reconcile_successor_aim``: an AIM the
    successor changed since stays, and a source AIM changed since is not pulled in."""
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    with Store() as store:
        store.set_aim(SID, "build B2: tp#1", set_by=AIM_SET_BY_USER)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
        assert [r.aim for r in store.list_aim_history(new)] == ["build B2: tp#1"]
        store.set_aim(new, "the successor's own goal", set_by=AIM_SET_BY_USER)
        store.set_aim(SID, "source changed later", set_by=AIM_SET_BY_USER)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert cli.main(["continue-session", "accept", tid]) == 0
    with Store() as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history(new)] == [
            ("tp#1 shipped", "user"),
            ("build B2: tp#1", "user"),
            ("the successor's own goal", "user"),
        ]
        successor = store.get(new)
        assert successor is not None and successor.aim == "the successor's own goal"
        assert successor.first_aim == "tp#1 shipped"


def test_carry_first_aim_passes_the_root_down_the_chain() -> None:
    with Store() as store:
        for sid, aims in (("root", ["goal", "box 1"]), ("mid", ["box 2"]), ("leaf", ["box 3"])):
            store.ensure(sid, cwd="/repo")
            for aim in aims:
                store.set_aim(sid, aim)
        assert store.carry_first_aim("mid", "root")
        assert store.carry_first_aim("leaf", "mid")
        assert not store.carry_first_aim("leaf", "mid")  # idempotent
        assert not store.carry_first_aim("leaf", "nobody")  # no source history: no-op
        assert [r.aim for r in store.list_aim_history("leaf")] == ["goal", "box 3"]
        assert store.count_aim_history("leaf") == 2


def _source_aims(*revisions: tuple[str, str | None]) -> None:
    """Replace the source's AIM history with *revisions* (``(aim, set_by)``, oldest first)."""
    with Store() as store:
        store.conn.execute("DELETE FROM aim_history WHERE session_id = ?", (SID,))
        store.conn.commit()
        store.update_fields(SID, aim=None)
        for aim, set_by in revisions:
            store.set_aim(SID, aim, set_by=set_by)


def _accepted_successor(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Hand the source over and accept in the successor; return (transfer id, successor id)."""
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    return tid, new


def test_b6_successor_takes_the_latest_user_aim(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6 (a): user "A", tool "A: tp#1", user "B" → current AIM "B", `/aim (1)` "A"."""
    _source_aims(("A", AIM_SET_BY_USER), ("A: tp#1", AIM_SET_BY_TOOL), ("B", AIM_SET_BY_USER))
    _, new = _accepted_successor(harness, monkeypatch)
    with Store() as store:
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == "B" and successor.first_aim == "A"
        history = store.list_aim_history(new)
        assert [(r.aim, r.set_by) for r in history] == [("A", "user"), ("B", "user")]


@pytest.mark.parametrize(
    ("current", "expected"),
    [("B: tp#5, #6", "B"), ("tp#5", "A")],
    ids=["run-stripped-current", "run-only-current-falls-back-to-first"],
)
def test_b6_legacy_source_without_stamps(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, current: str, expected: str
) -> None:
    """B6 (b): unstamped history "A" then *current* → the current AIM without its tp id
    run, or the first AIM when the current one is only a run."""
    _source_aims(("A", None), (current, None))
    _, new = _accepted_successor(harness, monkeypatch)
    with Store() as store:
        successor = store.get(new)
        assert successor is not None
        assert successor.aim == expected and successor.first_aim == "A"


def test_b6_chain_keeps_the_user_aim_set_in_the_middle_session() -> None:
    """B6 (c): A→B→C — the AIM the user set in B reaches C; B's own carried stamp lets a
    tool rewrite in B fall back to it too."""
    seed = continue_session._successor_aim  # pylint: disable=protected-access
    reconcile = continue_session._reconcile_successor_aim  # pylint: disable=protected-access
    with Store() as store:
        store.ensure("a", cwd="/repo")
        store.set_aim("a", "root goal", set_by=AIM_SET_BY_USER)
        for source, target in (("a", "b"), ("b", "c")):
            if source == "b":
                store.set_aim("b", "B goal", set_by=AIM_SET_BY_USER)
                store.set_aim("b", "B goal: tp#9", set_by=AIM_SET_BY_TOOL)
            hop = SimpleNamespace(source_session=source, target_session=target, source_aim="")
            text, set_by = seed(store, hop)
            store.create_draft(target, "/repo", text, aim_set_by=set_by)
            store.carry_first_aim(target, source)
            assert not reconcile(store, hop)
            if target == "b":
                assert store.latest_user_aim("b") == ("root goal", "user")
        leaf = store.get("c")
        assert leaf is not None
        assert leaf.aim == "B goal" and leaf.first_aim == "root goal"
        assert store.latest_user_aim("c") == ("B goal", "user")


def test_b6_reconcile_successor_aim_is_idempotent(harness: _Harness) -> None:
    """B6 (d): the user changes the source AIM after `start`; the first reconcile moves
    the successor to it, the second returns False and adds no history row."""
    tid = _opened_transfer(harness)
    with Store() as store:
        store.set_aim(SID, "changed after start", set_by=AIM_SET_BY_USER)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        reconcile = continue_session._reconcile_successor_aim  # pylint: disable=protected-access
        assert reconcile(store, transfer)
        rows = store.count_aim_history(transfer.target_session)
        assert not reconcile(store, transfer)
        assert store.count_aim_history(transfer.target_session) == rows
        successor = store.get(transfer.target_session)
        assert successor is not None and successor.aim == "changed after start"


def _successor_stamps(new: str) -> list[tuple[str, str | None]]:
    with Store() as store:
        return [(r.aim, r.set_by) for r in store.list_aim_history(new)]


def _null_rows() -> int:
    with Store() as store:
        row = store.conn.execute(
            "SELECT COUNT(*) AS n FROM aim_history WHERE set_by IS NULL"
        ).fetchone()
    return int(row["n"])


@pytest.mark.parametrize(
    ("revisions", "expected"),
    [
        (
            (("A", AIM_SET_BY_LAUNCH), ("B", AIM_SET_BY_LAUNCH)),
            [("A", "launch"), ("B", "launch")],
        ),
        ((("A", None), ("B", None)), [("A", "relay"), ("B", "relay")]),
        ((("A", AIM_SET_BY_LAUNCH), ("B", AIM_SET_BY_TOOL)), [("A", "launch"), ("B", "tool")]),
    ],
    ids=["launch-only-source", "null-only-source", "tool-current-aim"],
)
def test_tp1991_successor_rows_carry_the_source_stamp(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    revisions: tuple[tuple[str, str | None], ...],
    expected: list[tuple[str, str | None]],
) -> None:
    """Without a ``user`` row the successor's rows take the matching source row's stamp;
    an unstamped source row becomes ``relay`` — never NULL."""
    _source_aims(*revisions)
    _, new = _accepted_successor(harness, monkeypatch)
    assert _successor_stamps(new) == expected


def test_tp1991_fallback_aims_are_stamped() -> None:
    """The recorded ``source_aim`` without a matching row → ``relay``; the generic pointer
    (ccc's own text) → ``tool``."""
    seed = continue_session._successor_aim  # pylint: disable=protected-access
    with Store() as store:
        store.ensure("bare", cwd="/repo")
        recorded = SimpleNamespace(source_session="bare", source_aim="recorded at start")
        assert seed(store, recorded) == ("recorded at start", "relay")
        pointer = SimpleNamespace(source_session="bare0000-0000", source_aim="")
        assert seed(store, pointer) == (
            "continue the work handed over by session bare0000",
            "tool",
        )


def test_tp1991_accept_resync_keeps_the_resolved_stamp(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's AIM changes between ``start`` and ``accept`` (no ``user`` row): the
    re-synced successor row carries the stamp of the source row holding it."""
    _source_aims(("A", None))
    tid = _opened_transfer(harness)
    with Store() as store:
        store.set_aim(SID, "changed after start", set_by=AIM_SET_BY_LAUNCH)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _successor_stamps(new) == [("A", "relay"), ("changed after start", "launch")]


def test_tp1991_relay_round_trip_writes_no_null_row(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start → accept → duplicate accept on a stamped source: no NULL row anywhere in
    ``aim_history``, and the duplicate accept writes no AIM row at all."""
    assert _null_rows() == 0
    tid, new = _accepted_successor(harness, monkeypatch)
    assert _null_rows() == 0
    rows = _successor_stamps(new)
    assert rows and all(by for _aim, by in rows)
    assert cli.main(["continue-session", "accept", tid]) == 0  # the duplicate accept
    assert _successor_stamps(new) == rows
    assert _null_rows() == 0


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("exit 3\n", "exit 3"),
        ("echo not json\n", "not JSON"),
        ("echo '{\"ok\": false}'\n", '"ok": true'),
        ("head -c 70000 /dev/zero | tr '\\0' x\n", "exceeds"),
        ("sleep 5\n", "timed out"),
    ],
)
def test_a_failing_hook_leaves_the_transfer_opened(  # pylint: disable=too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    why: str,
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(
        monkeypatch,
        [_script(tmp_path, "bad.sh", body)],
        window=0,
        timeout=1 if why == "timed out" else 30,
    )
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert why in capsys.readouterr().err
    assert _state(tid) == "opened"
    with Store() as store:
        transfer = store.get_transfer(tid)
        source = store.get(SID)
    assert transfer is not None and why in transfer.failure
    assert source is not None and not source.handed_off_to


def test_accept_refuses_the_wrong_session_and_the_wrong_account(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from command_center import accounts  # pylint: disable=import-outside-toplevel

    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1  # still the SOURCE session
    assert "must run inside the successor" in capsys.readouterr().err
    _as_successor(monkeypatch, harness, tid)
    monkeypatch.setattr(accounts, "env_config_dir", lambda: str(harness.work))
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert "does not bill" in capsys.readouterr().err
    assert _state(tid) == "opened"
    assert cli.main(["continue-session", "accept", "t-missing"]) == 1


def _relay_state_dir() -> Path:
    path = Path(os.environ["CC_RELAY_STATE_DIR"])  # pinned under tmp_path by conftest
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_accept_writes_the_retired_marker_0600_and_finalize_keeps_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import relay_state  # pylint: disable=import-outside-toplevel

    base = _relay_state_dir()
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert not relay_state.retired_path(SID).exists()  # nothing before the accept event
    assert cli.main(["continue-session", "accept", tid]) == 0
    marker = base / "retired" / f"{SID}.json"
    body = json.loads(marker.read_text(encoding="utf-8"))
    assert body["transfer"] == tid and body["successor"] == new and body["at"] > 0
    assert oct(marker.stat().st_mode & 0o777) == "0o600"
    assert oct(marker.parent.stat().st_mode & 0o777) == "0o700"
    assert not [p for p in marker.parent.iterdir() if p.name != marker.name]  # no temp left
    # accept finalized at once; a duplicate accept re-finalizes and keeps the marker
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert json.loads(marker.read_text(encoding="utf-8")) == body


def test_finalize_writes_a_missing_retired_marker(harness: _Harness) -> None:
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    base = _relay_state_dir()
    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)  # accepted before the marker existed
        transfer = store.get_transfer(tid)
    assert transfer is not None
    assert harness.start("-w", "0") == 0
    body = json.loads((base / "retired" / f"{SID}.json").read_text(encoding="utf-8"))
    assert body["transfer"] == tid and body["successor"] == transfer.target_session


def test_finalize_twice_keeps_the_same_close_token(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash before the finalized CAS re-runs finalize: the close token is never replaced."""
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        with monkeypatch.context() as patch:  # the first finalizer dies before its CAS
            patch.setattr(Store, "transition_transfer", lambda *_a, **_k: False)
            assert not continue_session.finalize(store, transfer)
        first = store.get(SID)
        assert first is not None and first.close_token and first.close_requested_at > 0
        assert store.claim_close(SID, first.close_token) > 0  # a closer holds it in flight
        assert continue_session.finalize(store, transfer)
        again = store.get(SID)
        assert again is not None and again.close_token == first.close_token
        assert again.close_requested_at == 0  # the in-flight claim was not re-armed
        assert _state(tid) == "finalized"


def test_b7_finalize_keeps_the_source_aim_and_its_history(harness: _Harness) -> None:
    """finalize never writes the source AIM: the handoff shows as handed_off + marker."""
    from command_center.models import handoff_marker  # pylint: disable=C0415
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
        assert transfer is not None
        before = store.get(SID)
        assert before is not None
        history = [(r.aim, r.set_by) for r in store.list_aim_history(SID)]
        assert continue_session.finalize(store, transfer)
        source = store.get(SID)
        assert source is not None
        assert source.aim == before.aim == "tp#1 shipped"
        assert [(r.aim, r.set_by) for r in store.list_aim_history(SID)] == history
        target = transfer.target_session
        assert source.handed_off_to == target and source.status == "handed_off"
        assert handoff_marker(source) == f"⇢ {target[:8]}"
    assert _state(tid) == "finalized"


def test_no_retired_marker_without_the_relay_state_dir(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import relay_state  # pylint: disable=import-outside-toplevel

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert _state(tid) == "finalized"
    assert not relay_state.state_dir().exists()  # inert: the hooks are not installed


def test_a_retired_marker_write_failure_never_blocks_accept(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import relay_state  # pylint: disable=import-outside-toplevel

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    _relay_state_dir()
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(relay_state, "write_retired", boom)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "retired marker" in capsys.readouterr().err
    assert _state(tid) == "finalized"


def _arm_await(session_id: str) -> int:
    from command_center.await_store import SourceSpec  # pylint: disable=import-outside-toplevel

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


def _held_by(session_id: str) -> int:
    """A group *session_id* already holds by a path the arm-time refusal does not cover
    (a build before it): armed on a scratch session, then moved by hand."""
    with Store() as store:
        store.ensure("scratch-holder", cwd="/repo")
    gid = _arm_await("scratch-holder")
    with Store() as store:
        store.conn.execute("UPDATE await_groups SET session_id = ? WHERE id = ?", (session_id, gid))
        store.conn.commit()
    return gid


def _ok_hook(tmp_path: Path, log: Path) -> str:
    return _script(tmp_path, "ok.sh", f"echo ran >> {log}\necho '{{\"ok\": true}}'\n")


def test_a_failing_hook_moves_no_await_and_a_retry_moves_it_exactly_once(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    assert _group(gid).transfer_id == tid  # reserved by start, with the transfer
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "bad.sh", "exit 3\n")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    # 0, 10, 30, 70 s of a 420 s window: the attempt cap (4) ends it
    assert "after 4 attempts" in err and "still opened" in err
    assert _state(tid) == "opened"
    with Store() as store:
        failed = store.get_transfer(tid)
    assert failed is not None and failed.failure.startswith("hook:")
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (SID, tid)  # no rebind
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["next_steps"] == [
        f"await group {gid} (armed) now wakes this session (`ccc await -l` lists it)"
    ]
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (new, "")
    assert (group.config_dir, group.cwd, group.no_codex) == (str(harness.private), "/repo", True)
    assert _state(tid) == "finalized"
    assert cli.main(["continue-session", "accept", tid]) == 0  # a retry after success
    assert "await group" not in capsys.readouterr().out
    with Store() as store:
        assert len(store.list_awaits(include_inactive=True)) == 1
        assert store.active_await(SID) is None
    assert _group(gid).updated_at == group.updated_at  # moved exactly once


def test_accept_refuses_before_any_hook_when_the_successor_holds_an_await(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    held = _held_by(new)
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {held}" in err and f"ccc await -d {held}" in err
    assert not log.exists()  # refused before any hook ran
    assert _state(tid) == "opened"
    assert (_group(gid).session_id, _group(gid).transfer_id) == (SID, tid)


def test_accept_rebinds_a_blocked_await(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gid = _arm_await(SID)
    with Store() as store:
        assert store.block_group(gid, "no viable source", 1, from_states=("armed",))
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    assert cli.main(["continue-session", "accept", tid]) == 0
    group = _group(gid)
    assert (group.state, group.session_id, group.blocked_reason) == (
        "blocked",
        new,
        "no viable source",
    )


# ------------------------------------------------------------------ late arms (D13 e-g)
def test_a_group_armed_after_start_is_reserved_at_arm_and_moves_on_accept(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)  # the source held no group at start
    gid = _arm_await(SID)  # OLD arms after start returned EXIT_WAITING
    assert _group(gid).transfer_id == tid  # reserved in the arm transaction
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["next_steps"] == [
        f"await group {gid} (armed) now wakes this session (`ccc await -l` lists it)"
    ]
    group = _group(gid)
    assert (group.session_id, group.config_dir, group.transfer_id) == (
        new,
        str(harness.private),
        "",
    )


def test_arming_the_pending_successor_or_the_retired_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from command_center.await_store import AwaitRefused  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    with pytest.raises(AwaitRefused, match=f"accept {tid}"):
        _arm_await(new)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "ran.log")])
    assert cli.main(["continue-session", "accept", tid]) == 0
    with pytest.raises(AwaitRefused, match="handed off"):
        _arm_await(SID)
    gid = _arm_await(new)  # the successor owns the work now: it may wait
    with Store() as store:
        assert store.list_awaits(SID, include_inactive=True) == []
        assert [g.id for g, _ in store.list_awaits(new)] == [gid]


@pytest.mark.parametrize("reserved_at_arm", [True, False])
def test_a_late_arm_colliding_with_the_successors_group_refuses_before_any_hook(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reserved_at_arm: bool,
) -> None:
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    held = _held_by(new)
    late = _arm_await(SID)  # OLD arms after start
    if not reserved_at_arm:  # a group a build without the arm-time join left unreserved
        with Store() as store:
            store.conn.execute("UPDATE await_groups SET transfer_id = NULL WHERE id = ?", (late,))
            store.conn.commit()
    owner = tmp_path / "owner"  # what a real hook (ticket ownership) would move
    hook = _script(tmp_path, "own.sh", f"echo {new} > {owner}\necho '{{\"ok\": true}}'\n")
    _hooks(monkeypatch, [hook])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {held}" in err and f"ccc await -d {held}" in err
    assert "no hook ran" in err
    assert not owner.exists()  # ownership unchanged: the hook never ran
    assert _state(tid) == "opened"
    group = _group(late)
    assert (group.session_id, group.transfer_id) == (SID, tid if reserved_at_arm else "")
    assert _group(held).session_id == new


def test_a_fresh_delivery_refuses_accept_retryably(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time  # pylint: disable=import-outside-toplevel

    gid = _arm_await(SID)
    event: dict[str, Any] = {"event_id": "e", "payload": "{}", "remote_epoch": 1, "watermark": "w"}
    with Store() as store:
        src = store.lease_due_sources(1_800_000_120)[0][0]
        token = store.fire_group(gid, src.id, src.lease_token, now=1_800_000_120, **event)
        assert token and store.mark_delivering(gid, token, int(time.time()))  # resuming OLD
    tid = _opened_transfer(harness)
    new = _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "ran.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert f"await group {gid} is being delivered" in err and "run accept again" in err
    assert not log.exists() and _state(tid) == "opened"
    assert (_group(gid).state, _group(gid).session_id) == ("delivering", SID)
    with Store() as store:  # the delivery never finished: it ages past the stale limit
        store.conn.execute(
            "UPDATE await_groups SET updated_at = updated_at - ? WHERE id = ?", (15 * 60, gid)
        )
        store.conn.commit()
    assert cli.main(["continue-session", "accept", tid]) == 0  # the retry goes through
    group = _group(gid)
    assert (group.state, group.session_id) == ("fired", new)
    assert group.delivery_token != token
    assert log.exists()


def test_status_names_the_recovery_step(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["state"] == "opened" and "relaunches it" in data["recovery"]
    assert cli.main(["continue-session", "status", "-s", SID]) == 0
    out = capsys.readouterr().out
    assert tid in out and "next:" in out
    assert cli.main(["continue-session", "status", "t-missing"]) == 1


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


def test_abort_prepared_to_failed(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:  # a start that died before its launch left it prepared
        store.conn.execute("UPDATE transfers SET state = 'prepared' WHERE transfer_id = ?", (tid,))
        store.conn.commit()
    capsys.readouterr()
    assert _abort(tid, "-r", "launch never ran", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["changed"] and (data["was"], data["state"]) == ("prepared", "failed")
    assert "continue-session start" in data["next"]
    transfer = _transfer(tid)
    assert transfer.state == "failed" and transfer.failure == "aborted: launch never ran"
    assert _target_row(tid).archived
    source = _source_row()
    assert not source.handed_off_to and not source.close_requested_at
    with Store() as store:
        assert store.active_transfer(SID) is None  # the source may start a new transfer


@pytest.mark.parametrize("draft", [True, False])
def test_abort_opened_releases_await_groups(
    harness: _Harness, capsys: pytest.CaptureFixture[str], draft: bool
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    assert _group(gid).transfer_id == tid
    target = _transfer(tid).target_session
    if not draft:  # the successor's tab started (claude cleared the draft flag)
        with Store() as store:
            store.clear_draft(target)
    capsys.readouterr()
    assert _abort(tid) == 0
    out = capsys.readouterr().out
    assert f"transfer {tid} opened → failed (aborted: by hand)" in out
    assert "released 1 await group(s)" in out and "next:" in out
    transfer = _transfer(tid)
    assert transfer.state == "failed" and transfer.failure == "aborted: by hand"
    group = _group(gid)
    assert not group.transfer_id and group.session_id == SID  # back with the source
    row = _target_row(tid)
    assert bool(row.archived) is draft  # a started successor is never archived (nor killed)
    if not draft:
        assert f"successor {target} was started and stays open" in out


def test_abort_accepted_refused(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
    before = _transfer(tid)
    capsys.readouterr()
    assert _abort(tid, "-r", "too late") == 1
    err = capsys.readouterr().err
    assert "ownership already moved" in err
    assert f"`ccc continue-session accept {tid}`" in err
    after = _transfer(tid)
    assert after.to_dict() == before.to_dict()  # unchanged, failure text included
    assert _group(gid).transfer_id == tid  # the reservation is untouched
    assert not _target_row(tid).archived
    assert _abort(tid, "-j") == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and not data["changed"] and data["state"] == "accepted"


@pytest.mark.parametrize("terminal", ["finalized", "failed"])
def test_abort_terminal_idempotent(
    harness: _Harness, capsys: pytest.CaptureFixture[str], terminal: str
) -> None:
    if terminal == "finalized":
        assert harness.start() == 0
        with Store() as store:
            (transfer,) = store.transfers_of(SID)
        tid = transfer.transfer_id
    else:
        tid = _opened_transfer(harness)
        assert _abort(tid, "-r", "first") == 0
    before = _transfer(tid)
    capsys.readouterr()
    assert _abort(tid, "-r", "second") == 0
    out = capsys.readouterr().out
    assert f"already {terminal}" in out and "nothing changed" in out
    assert _transfer(tid).to_dict() == before.to_dict()
    assert _abort(tid, "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and not data["changed"] and data["state"] == terminal


def test_abort_unknown_id(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    del harness
    assert _abort("t-missing") == 1
    assert "no such transfer t-missing" in capsys.readouterr().err
    assert _abort("t-missing", "-j") == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and data["state"] == ""


def test_abort_transfer_core_returns_code_and_message(harness: _Harness) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:
        code, message = continue_session.abort_transfer(store, tid, "successor dead: x", 5)
        assert (code, message.startswith("aborted: ")) == (0, True)
        assert continue_session.abort_transfer(store, tid, "again", 6)[0] == 0
    assert _transfer(tid).failure == "aborted: successor dead: x"


def test_accept_after_abort_refuses(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = tmp_path / "hooks.log"
    tid = _opened_transfer(harness)
    assert _abort(tid, "-r", "successor hung") == 0
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"transfer {tid} is failed: aborted: successor hung" in capsys.readouterr().err
    assert not log.exists()  # no hook ran: ownership never moved
    assert _state(tid) == "failed"
    assert not _source_row().handed_off_to


def test_accept_refused_records_accept_refused_at(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2172 D13: the successor's refused accept on a failed transfer is recorded (the
    daemon sweep's orphan close keys on it); an outside caller's refusal is not."""
    tid = _opened_transfer(harness)
    assert _abort(tid, "-r", "successor hung") == 0
    with Store() as store:
        assert store.get_transfer(tid).accept_refused_at == 0  # type: ignore[union-attr]
        assert not store.record_accept_refusal(tid, "someone-else", 5)  # not the target
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    assert cli.main(["continue-session", "accept", tid]) == 1
    with Store() as store:
        assert store.get_transfer(tid).accept_refused_at == 0  # type: ignore[union-attr]
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "hooks.log")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"transfer {tid} is failed: aborted: successor hung" in capsys.readouterr().err
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None and transfer.state == "failed"
    assert transfer.accept_refused_at > 0


def test_status_shows_aborted_reason(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert f"`ccc continue-session abort {tid}`" in before["recovery"]  # names the verb
    assert _abort(tid, "-r", "stuck since monday") == 0
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid]) == 0
    out = capsys.readouterr().out
    assert "failed" in out and "last failure: aborted: stuck since monday" in out
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["failure"] == "aborted: stuck since monday"
    assert "aborted: stuck since monday" in data["recovery"]


def test_abort_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "abort", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--reason REASON" in out and "-j, --json" in out


# ------------------------------------- successor liveness + one relaunch (tp#2172 D4/D5)


class _World:  # pylint: disable=too-many-instance-attributes  # the successor side of a wait
    """A fake wall clock tied to the harness clock, a fake registry for successors and a
    per-poll script standing in for the successor tabs (claim, register, write, accept)."""

    def __init__(
        self, harness: _Harness, adapter: _Adapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from command_center import models  # pylint: disable=import-outside-toplevel
        from command_center import store as store_module  # pylint: disable=C0415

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
        from command_center import config  # pylint: disable=import-outside-toplevel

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
        from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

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


def _relaunched_once(world: _World, why: str) -> tuple[Any, Any]:
    """Two transfers: the first failed for *why*, the second finalized; two launches."""
    first, second = _transfers()
    assert first.state == "failed" and first.failure == f"aborted: successor dead: {why}"
    assert second.state == "finalized"
    assert world.harness.launches == [first.target_session, second.target_session]
    assert first.prompt_sha256 == second.prompt_sha256  # same snapshot, same text
    assert first.facts_snapshot == second.facts_snapshot
    return first, second


def test_start_relaunch_after_draft_never_started(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:  # the relaunched tab starts and accepts
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    first, _second = _relaunched_once(world, "never-started")
    assert world.harness.clock >= continue_session.LAUNCH_GRACE_S
    with Store() as store:
        job = store.get(first.target_session)
        assert job is not None and job.archived  # the never-started draft is archived
    assert "finalized:" in capsys.readouterr().out


def test_launch_passes_no_grant_to_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``_launch`` makes the successor tab check-only (tp#1534): ``--no-grant``."""
    from command_center import terminal

    seen: dict[str, Any] = {}

    def _record(session_id: str, **kwargs: Any) -> str:
        seen.update(kwargs, session_id=session_id)
        return "iterm_api"

    monkeypatch.setattr(terminal, "start_job_launch", _record)
    assert continue_session._launch("abc", timeout=5.0) == "iterm_api"  # pylint: disable=W0212
    assert seen["no_grant"] is True and seen["session_id"] == "abc"


def _trust_only_exact(monkeypatch: pytest.MonkeyPatch, ancestors_ok: Callable[[], bool]) -> None:
    """``is_trusted``: True for the exact key (``_preflight``), *ancestors_ok()* for the walk."""
    from command_center import accounts

    def _is_trusted(*_a: Any, ancestors: bool = False, **_k: Any) -> bool:
        return ancestors_ok() if ancestors else True

    monkeypatch.setattr(accounts, "is_trusted", _is_trusted)


def test_start_refuses_on_the_source_side_when_the_folder_is_untrusted(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _trust_only_exact(monkeypatch, lambda: False)
    assert harness.start() != 0
    err = capsys.readouterr().err
    assert harness.launches == []
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure.startswith("launch:") and "not trusted" in transfer.failure
    with Store() as store:
        job = store.get(transfer.target_session)
        assert job is not None and job.archived
    assert "not trusted" in err and "re-run start" in err and "error:" in err


def test_start_relaunch_refuses_when_trust_vanished_before_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = {"ok": True}
    _trust_only_exact(monkeypatch, lambda: trusted["ok"])

    def script(w: _World) -> None:
        if len(w.harness.launches) == 1:
            trusted["ok"] = False  # revoked while the first successor never started

    world.script = script
    assert world.harness.start() != 0
    assert len(world.harness.launches) == 1
    failures = sorted(t.failure for t in _transfers())  # the relaunch never opened (opened_at 0)
    assert len(failures) == 2 and failures[0] == "aborted: successor dead: never-started"
    assert failures[1].startswith("launch:") and "not trusted" in failures[1]


def test_start_no_registry_entry_within_start_grace_no_abort(world: _World) -> None:
    def script(w: _World) -> None:
        if w.harness.clock == 2:
            w.claim()  # the draft clears; claude has not registered yet
        elif w.harness.clock >= 32:  # 30 s after the clear, still unregistered: then accept
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1
    assert transfer.target_launched_at == world.base + 2000  # stamped by the claim


def test_start_never_registered_after_grace_relaunches(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.claim()

    world.script = script
    assert world.harness.start() == 0
    first, _second = _relaunched_once(world, "never-registered")
    grace = continue_session.START_GRACE_DEFAULT_S
    assert 2 + grace <= world.polls[-1] <= 2 + grace + continue_session.ACCEPT_POLL_SEC
    assert first.target_launched_at == world.base + 2000
    assert "died: never-registered" in capsys.readouterr().out


def test_start_grace_zero_aborts_unregistered_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(continue_session.START_GRACE_ENV, "0")

    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.claim()

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "never-registered")
    assert world.polls[:2] == [0.0, 2.0]  # the poll right after the clear aborted it


def test_start_registered_pid_gone_aborts_at_once(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.start_up()
        elif w.harness.clock == 10:
            w.registered.clear()  # the tab was closed: the process is gone

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "process-gone")
    # missing at 10 and 12 → dead at 12, long inside the 90 s start grace
    assert world.polls[:7] == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0]
    assert "died: process-gone" in capsys.readouterr().out


def test_start_pid_missing_one_poll_no_abort(world: _World) -> None:
    def script(w: _World) -> None:
        clock = w.harness.clock
        if clock == 2:
            w.start_up()
        elif clock == 10:
            w.registered.clear()  # one poll without its registry entry (a rewrite)
        elif clock == 12:
            w.registered.add(w.target)
        elif clock >= 20:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1


def test_start_stuck_successor_no_accept_relaunches(world: _World) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.start_up(prompted=True)  # registered, prompted, its transcript never grows again

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "no-accept")
    stuck = continue_session.NO_ACCEPT_DEFAULT_S
    assert 2 + stuck <= world.polls[-1] <= 2 + stuck + continue_session.ACCEPT_POLL_SEC


def test_start_no_accept_counts_as_the_one_relaunch(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "60")

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=True)  # each successor gets its first prompt and then hangs

    world.script = script
    assert world.harness.start() == 1
    assert [t.state for t in _transfers()] == ["failed", "failed"]
    assert [t.accept_refused_at for t in _transfers()] == [0, 0]  # had turns: never orphaned
    assert "successor died twice: no-accept; no-accept; nothing moved" in capsys.readouterr().err


def test_start_second_death_exits_1(world: _World, capsys: pytest.CaptureFixture[str]) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 1 and w.harness.clock == 2:
            w.claim()  # the first clears and never registers; the second never starts

    world.script = script
    assert world.harness.start() == 1
    first, second = _transfers()
    assert first.failure == "aborted: successor dead: never-registered"
    assert second.failure == "aborted: successor dead: never-started"
    assert first.state == second.state == "failed"
    with Store() as store:
        assert store.active_transfer(SID) is None
        source = store.get(SID)
        assert source is not None and not source.handed_off_to and not source.close_requested_at
    err = capsys.readouterr().err
    assert "successor died twice: never-registered; never-started; nothing moved" in err
    assert len(world.harness.launches) == 2


def test_start_relaunch_names_first_target(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    first, second = _relaunched_once(world, "never-started")
    out = capsys.readouterr().out
    line = (
        f"relaunched: successor {second.target_session} (first {first.target_session} "
        "died: never-started)"
    )
    assert line in out
    assert out.index(f"opened: successor {first.target_session}") < out.index(line)
    assert out.index(line) < out.index(f"opened: successor {second.target_session}")
    assert out.index(f"opened: successor {second.target_session}") < out.index("finalized:")


def test_start_heartbeat_written_each_poll(world: _World) -> None:
    def script(w: _World) -> None:
        if len(w.polls) >= 5:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    assert len(world.heartbeats) == 5
    for now, pid, beat in world.heartbeats:  # every poll wrote this call's pid and its time
        assert pid == os.getpid() and beat == now
    assert [beat for _now, _pid, beat in world.heartbeats] == sorted(
        {beat for _now, _pid, beat in world.heartbeats}
    )


def test_start_effective_wait_fits_budget(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:  # the relaunch is alive and busy, never accepts
            if w.target not in w.registered:
                w.start_up()
            w.write(w.target)

    world.script = script
    assert world.harness.start() == continue_session.EXIT_WAITING
    wait = continue_session.effective_wait(continue_session.ACCEPT_WAIT_DEFAULT_SEC, 0, [])
    assert "accept wait: 420s (effective -w)" in capsys.readouterr().err
    # the relaunch waits only the REST of the one -w budget: the call stays under the cap
    assert world.harness.clock < wait + continue_session.ACCEPT_POLL_SEC
    assert wait + continue_session.START_CALL_MARGIN_SEC <= continue_session.START_CALL_BUDGET_SEC
    first, second = _transfers()
    assert first.state == "failed" and second.state == "opened"
    assert second.start_pid == os.getpid() and second.start_heartbeat_at > 0


def test_successor_state_knob_invalid_falls_back_with_a_note(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.START_GRACE_ENV, "soon")
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "0")
    watch = continue_session.SuccessorWatch.from_env()
    assert watch.start_grace_s == continue_session.START_GRACE_DEFAULT_S
    assert watch.no_accept_s == continue_session.NO_ACCEPT_DEFAULT_S
    err = capsys.readouterr().err
    assert continue_session.START_GRACE_ENV in err and continue_session.NO_ACCEPT_ENV in err


# ------------------------------------------------- dead:no-first-turn (tp#2326 D3/D4/D7)


def _ledger_row(target: str, state: str) -> None:
    """A ``start_job`` input-ledger row of *target* in *state*."""
    from command_center.bridge_store import Input  # pylint: disable=import-outside-toplevel

    with Store() as store:
        store.insert_input(
            Input(input_id=f"in-{target}", session_id=target, kind="start_job", state=state)
        )


def _ledger_states(target: str) -> list[str]:
    with Store() as store:
        return [r.state for r in store.inputs_for(target, 0, 2**62)]


def _claimed(world: _World) -> Any:
    """One ``opened`` transfer whose successor is claimed and registered, no transcript."""
    assert world.harness.start("-w", "0") == continue_session.EXIT_WAITING
    world.claim()
    world.registered.add(world.target)
    (transfer,) = _transfers()
    return transfer


def _verdict(world: _World, transfer: Any, after_s: float) -> str:
    """``successor_state`` *after_s* seconds after the successor's launch."""
    world.harness.clock = (transfer.target_launched_at - world.base) / 1000 + after_s
    with Store() as store:
        return continue_session.successor_state(
            store, world.adapter, transfer, world.now(), continue_session.SuccessorWatch()
        )


def test_successor_without_first_prompt_is_no_first_turn_after_the_window(
    world: _World,
) -> None:
    transfer = _claimed(world)
    _ledger_row(transfer.target_session, "pending")
    window = continue_session.NO_ACCEPT_DEFAULT_S
    assert _verdict(world, transfer, window - 1) == continue_session.LIVE
    assert _verdict(world, transfer, window) == "dead:no-first-turn"
    assert _ledger_states(transfer.target_session) == ["pending"]  # read only, never advanced


@pytest.mark.parametrize("signal", ["transcript", "matched", "prompt_count", "no_origin"])
def test_any_first_turn_signal_makes_it_no_accept(world: _World, signal: str) -> None:
    transfer = _claimed(world)
    target = transfer.target_session
    if signal == "transcript":
        world.write_prompt(
            target,
            {
                "type": "user",
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "go"},
            },
        )
    elif signal == "no_origin":
        world.write_prompt(target)  # no ``origin`` key at all: older Claude Code, human
    elif signal == "matched":
        _ledger_row(target, "matched")
    else:
        _ledger_row(target, "pending")
        with Store() as store:
            store.conn.execute(
                "UPDATE sessions SET prompt_count = 1 WHERE session_id = ?", (target,)
            )
            store.conn.commit()
    assert _verdict(world, transfer, continue_session.NO_ACCEPT_DEFAULT_S) == "dead:no-accept"
    if signal == "prompt_count":
        assert _ledger_states(target) == ["pending"]


def test_tool_result_and_meta_records_are_no_first_turn(world: _World) -> None:
    transfer = _claimed(world)
    target = transfer.target_session
    world.write_prompt(
        target,
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result"}]}},
    )
    world.write_prompt(
        target, {"type": "user", "isMeta": True, "message": {"role": "user", "content": "ctx"}}
    )
    with Store() as store:
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is False
    assert _verdict(world, transfer, continue_session.NO_ACCEPT_DEFAULT_S) == "dead:no-first-turn"


def test_first_turn_seen_counts_an_unreadable_signal_as_seen(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = _claimed(world)

    def boom(*_args: Any, **_kwargs: Any) -> Path:
        raise PermissionError("denied")

    with Store() as store:
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is False
        monkeypatch.setattr(world.adapter, "transcript_path", boom)
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is True


def test_start_no_first_turn_aborts_without_relaunch(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    gid = _arm_await(SID)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.claim()  # registered and alive, its first prompt never submitted
            w.registered.add(w.target)

    world.script = script
    assert world.harness.start() == 1
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure == "aborted: successor dead: no-first-turn"
    assert transfer.accept_refused_at > 0  # tp#2326 D6: the orphan close is stamped
    assert len(world.harness.launches) == 1  # no relaunch
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to and not source.close_requested_at
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (SID, "")  # the reservation is released
    captured = capsys.readouterr()
    assert "relaunched:" not in captured.out
    err = captured.err
    assert f"successor {transfer.target_session} never received its first prompt" in err
    for cause in ("a trust dialog", "a stalled start hook", "did not submit the handoff"):
        assert cause in err
    assert "THIS session stays authoritative" in err and "run start again" in err


def test_start_no_accept_then_no_first_turn_died_twice(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "60")

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=len(w.harness.launches) == 1)  # only the first gets a turn

    world.script = script
    assert world.harness.start() == 1
    first, second = _transfers()
    assert first.failure == "aborted: successor dead: no-accept"
    assert second.failure == "aborted: successor dead: no-first-turn"
    # tp#2326 D6: only the no-first-turn successor is orphaned; the no-accept one had a turn
    assert first.accept_refused_at == 0 and second.accept_refused_at > 0
    err = capsys.readouterr().err
    assert "successor died twice: no-accept; no-first-turn; nothing moved" in err


def test_start_no_first_turn_accepted_before_the_abort_finalizes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_abort = continue_session.abort_transfer

    def accept_then_abort(
        store: Store, tid: str, reason: str, now: int, **kwargs: Any
    ) -> tuple[int, str]:
        world.accept()  # the successor accepted between the verdict and the abort
        return real_abort(store, tid, reason, now, **kwargs)

    monkeypatch.setattr(continue_session, "abort_transfer", accept_then_abort)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.claim()
            w.registered.add(w.target)

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1
    assert transfer.accept_refused_at == 0  # nothing aborted: never orphaned


def _status_json(tid: str, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    return data


def test_status_names_an_unsent_first_prompt(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.harness.start("-w", "0") == continue_session.EXIT_WAITING
    (transfer,) = _transfers()
    tid = transfer.transfer_id
    draft = _status_json(tid, capsys)
    assert draft["first_turn"] is None and "relaunches it" in draft["recovery"]
    world.claim()
    unsent = _status_json(tid, capsys)
    assert unsent["first_turn"] is False
    assert "first prompt is not submitted yet" in unsent["recovery"]
    assert "press Enter there" in unsent["recovery"]
    assert f"`ccc continue-session abort {tid}`" in unsent["recovery"]
    assert cli.main(["continue-session", "status", tid]) == 0
    assert "press Enter there" in capsys.readouterr().out
    world.write_prompt(transfer.target_session)
    sent = _status_json(tid, capsys)
    assert sent["first_turn"] is True
    assert f"`ccc continue-session accept {tid}`" in sent["recovery"]


def test_status_after_a_no_first_turn_failure(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    transfer = _claimed(world)
    tid = transfer.transfer_id
    with Store() as store:
        code, _message = continue_session.abort_transfer(
            store, tid, "sweep: successor dead: no-first-turn", world.now()
        )
    assert code == 0
    data = _status_json(tid, capsys)
    assert data["first_turn"] is None
    assert data["recovery"].startswith("nothing moved; the source stays authoritative")
    for cause in ("a trust dialog", "a stalled start hook", "did not submit the prompt"):
        assert cause in data["recovery"]
    assert cli.main(["continue-session", "status", tid]) == 0
    out = capsys.readouterr().out
    assert "closed by the daemon when idle" in out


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


def test_reuse_differing_dead_supersedes(world: _World) -> None:
    first = _first_opened(world)
    world.harness.clock += continue_session.LAUNCH_GRACE_S + 1  # never started: dead
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    old, new = _transfers()
    assert old.transfer_id == first.transfer_id
    assert old.state == "failed" and old.failure == "aborted: superseded"
    assert new.state == "finalized" and new.prompt_sha256 != old.prompt_sha256
    assert world.harness.launches == [old.target_session, new.target_session]
    assert "changed" in Path(new.handoff_path).read_text(encoding="utf-8")


def test_reuse_differing_live_drives_existing_file_unchanged(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _first_opened(world)
    world.start_up()  # the successor claimed its draft, registered and read the handoff
    before = Path(first.handoff_path).read_bytes()
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    world.script = _accept_on_first_poll
    capsys.readouterr()
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert transfer.prompt_sha256 == first.prompt_sha256  # driven as stored
    assert Path(first.handoff_path).read_bytes() == before
    assert world.harness.launches == [first.target_session]  # claimed: never relaunched
    err = capsys.readouterr().err
    assert f"transfer {first.transfer_id}'s successor" in err
    assert "is live (opened)" in err and "ignored from this call: handoff text" in err


def test_reuse_differing_live_note_names_ignored_account(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _first_opened(world)
    world.claim()  # starting: the draft cleared, claude not registered yet
    before = Path(first.handoff_path).read_bytes()
    world.script = _accept_on_first_poll
    capsys.readouterr()
    assert world.harness.start("-A", "work") == 0  # the later -A wins
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert transfer.target_config_dir == str(world.harness.private)
    assert Path(first.handoff_path).read_bytes() == before
    err = capsys.readouterr().err
    assert "is starting (opened)" in err
    assert "account -A work (the successor stays on account private)" in err
    assert "handoff text" not in err  # the text did not change


def test_reuse_identical_snapshot_reuses(world: _World, capsys: pytest.CaptureFixture[str]) -> None:
    first = _first_opened(world)
    before = Path(first.handoff_path).read_bytes()
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert Path(first.handoff_path).read_bytes() == before
    assert "ignored from this call" not in capsys.readouterr().err
    assert world.harness.launches == [first.target_session] * 2  # still a draft: relaunched


def test_reuse_concurrent_create_race(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another start inserts its transfer between this call's read and its create: the
    loser re-reads once and drives the winner's transfer (one transfer, one launch)."""
    real_create = Store.create_transfer
    winners: list[str] = []

    def racing_create(store: Store, transfer: Any, now: int) -> Any:
        if not winners:  # the concurrent start wins the INSERT first
            twin = dataclasses.replace(
                transfer,
                transfer_id="t-winner",
                target_session="winner-target",
                handoff_path=str(continue_session.handoff_path("t-winner")),
            )
            winners.append(real_create(store, twin, now).transfer_id)
        return real_create(store, transfer, now)

    monkeypatch.setattr(Store, "create_transfer", racing_create)
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert winners == ["t-winner"] and transfer.transfer_id == "t-winner"
    assert transfer.state == "finalized"
    assert world.harness.launches == ["winner-target"]


def test_no_with_different_refusal_left() -> None:
    source = Path(continue_session.__file__).read_text(encoding="utf-8")
    assert "with different" not in source


# ------------------------------------------------- accept finalizes the source (tp#1582)


def _closer(tid: str) -> list[str]:
    return ["close-now", "--handoff-transfer", tid, "--session", SID]


def _source_row() -> Any:
    with Store() as store:
        row = store.get(SID)
    assert row is not None
    return row


def test_accept_finalizes_an_idle_source_whose_start_timed_out(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reported sequence: start exits 3, the source sits idle, the successor accepts —
    the transfer is finalized, lineage moves (the AIM stays), ONE closer is spawned, and
    nothing runs in the source (no second start, no launch)."""
    tid = _opened_transfer(harness)  # start timed out: the source is idle from here on
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["source"] == {
        "session": SID,
        "state": "finalized",
        "capped": False,
        "alive": True,
        "closer": "spawned",
    }
    assert _state(tid) == "finalized"
    row = _source_row()
    assert row.aim == "tp#1 shipped"  # finalize never rewrites the source AIM
    assert row.handed_off_to == new and row.status == "handed_off"
    assert row.close_token and row.close_requested_at > 0  # pending: the closer claims it
    assert harness.spawned == [_closer(tid)]
    assert len(harness.launches) == 1  # only the timed-out start ever launched


def test_accept_text_names_the_source_line(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert f"source {SID[:8]} — finalized, closing its tab when idle" in capsys.readouterr().out


def test_accept_with_the_source_gone_finalizes_only(
    harness: _Harness,
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(fixture_session, "discover", list)  # no live registry entry
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert f"source {SID[:8]} gone — finalized" in capsys.readouterr().out
    assert _state(tid) == "finalized" and _source_row().handed_off_to
    assert not harness.spawned


def test_a_busy_source_start_still_running_keeps_one_token_for_its_own_stop(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start is still waiting in the source: the closer accept spawns refuses the busy
    source and hands the token back; start's own wait sees ``finalized``, and its Stop
    chain claims the SAME token."""
    from command_center import handoff_close  # pylint: disable=import-outside-toplevel
    from command_center.hooks import CLOSE_REQUEST_TTL_MS  # pylint: disable=C0415
    from command_center.models import CloseClaim, now_ms  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert harness.spawned == [_closer(tid)]
    token = _source_row().close_token

    def busy(_self: Any, session_id: str = "") -> list[LiveSession]:
        return [LiveSession(4242, session_id, "/repo", raw_status="busy", alive=True)]

    def no_kill(*_a: object) -> None:
        raise AssertionError("a busy source must never be signalled")

    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", busy)
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    monkeypatch.setattr(handoff_close, "_start_of", lambda _pid: "start-1")
    monkeypatch.setattr(cli.os, "kill", no_kill)
    assert cli.main(["close-now", "-H", tid, "-s", SID]) == 1  # the spawned closer, run inline
    row = _source_row()
    assert row.close_token == token and row.close_requested_at > 0  # handed back, pending
    with Store() as store:
        transfer = store.get_transfer(tid)
        assert continue_session.finalize(store, transfer)  # start's own wait: already done
        kind, claim = store.claim_after_turn(SID, now_ms(), CLOSE_REQUEST_TTL_MS)
    assert kind == "close" and isinstance(claim, CloseClaim) and claim.token == token


def test_a_capped_accept_finalizes_metadata_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:
        store.conn.execute("UPDATE transfers SET capped = 1 WHERE transfer_id = ?", (tid,))
        store.conn.commit()
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "finalized (capped: its tab stays open)" in capsys.readouterr().out
    assert _state(tid) == "finalized"
    row = _source_row()
    assert row.handed_off_to == new and not row.close_token and not row.close_requested_at
    assert not harness.spawned


def test_a_duplicate_accept_heals_a_crash_after_the_accepted_cas(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Accepted but never finalized (the live t1e301… state): accept again finalizes
    without re-running the hooks; a token already in flight spawns no second closer."""
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "hook.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    out = capsys.readouterr().out
    assert f"already accepted: transfer {tid} (accepted)" in out
    assert "closing its tab when idle" in out
    assert not log.exists()  # no hook ran again
    assert _state(tid) == "finalized" and harness.spawned == [_closer(tid)]
    with Store() as store:
        assert store.claim_close(SID, _source_row().close_token) > 0  # the closer holds it
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["already"] == "finalized" and data["source"]["closer"] == "in_flight"
    assert harness.spawned == [_closer(tid)]  # no needless second closer


def test_a_failed_closer_spawn_warns_and_a_retry_spawns_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    harness.spawn_ok = False
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "closer did not start" in capsys.readouterr().err
    harness.spawn_ok = True
    assert cli.main(["continue-session", "accept", tid]) == 0  # token still pending
    assert harness.spawned == [_closer(tid)] * 2


def test_a_hook_failure_finalizes_nothing_and_spawns_nothing(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "bad.sh", "exit 3\n")])
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert _state(tid) == "opened" and not _source_row().handed_off_to
    assert not harness.spawned


def test_a_finalize_failure_after_accept_only_warns(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3  # pylint: disable=import-outside-toplevel

    def boom(*_a: object, **_k: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(continue_session, "finalize", boom)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0  # accept succeeded
    out = capsys.readouterr()
    assert "was not finalized (database is locked)" in out.err and "never resume" in out.err
    assert json.loads(out.out)["source"]["state"] == "error"
    assert _state(tid) == "accepted" and not harness.spawned


def test_the_accepted_recovery_step_never_sends_the_source_back_to_start(
    harness: _Harness,
) -> None:
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
    step = continue_session.recovery_step(transfer, target_is_draft=False)
    assert f"in the successor run `ccc continue-session accept {tid}` again" in step
    assert "background" in step and "never resume" in step
    assert "continue-session start" not in step


# ------------------------------------------------------------------ capped path


def _capture_spawn(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from command_center import spawn  # pylint: disable=import-outside-toplevel

    calls: list[list[str]] = []

    def fake(args: list[str], *, internal: bool = True) -> bool:
        del internal
        calls.append(args)
        return True

    monkeypatch.setattr(spawn, "spawn_ccc", fake)
    return calls


@pytest.mark.usefixtures("fixture_session")
def test_handoff_command_reaches_the_model_on_a_seat_with_quota(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import handoff_capped, switch_intercept  # pylint: disable=C0415

    calls = _capture_spawn(monkeypatch)
    monkeypatch.setattr(handoff_capped, "is_capped", lambda *_a: (False, ""))
    for command in handoff_capped.HANDOFF_COMMANDS:
        assert switch_intercept.intercept(SID, command) is False
    assert not calls and capsys.readouterr().out == ""


@pytest.mark.usefixtures("fixture_session")
def test_capped_with_work_in_flight_refuses_and_names_the_cache_write_hit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import switch_intercept  # pylint: disable=import-outside-toplevel

    calls = _capture_spawn(monkeypatch)
    monkeypatch.setenv("CCC_HANDOFF_ASSUME_CAPPED", "1")
    assert switch_intercept.intercept(SID, "/cwork-to-cpriv") is True
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block"
    assert "/cwork-to-cpriv-cache-write-hit" in out["reason"] and "in flight" in out["reason"]
    assert not calls


def test_capped_and_clear_spawns_the_detached_start(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import switch_intercept  # pylint: disable=import-outside-toplevel

    del harness
    calls = _capture_spawn(monkeypatch)
    monkeypatch.setenv("CCC_HANDOFF_ASSUME_CAPPED", "1")
    capsys.readouterr()
    assert switch_intercept.intercept(SID, "/cwork-to-cpriv") is True
    assert calls == [["continue-session", "start", "--capped", "-A", "private", "-s", SID]]
    assert "a NEW session on private is queued" in json.loads(capsys.readouterr().out)["reason"]
    # the same account as the capped seat: refused, pointing to the other seat
    assert switch_intercept.intercept(SID, "/cwork-continue-in-new-session") is True
    assert "/cwork-to-cpriv-cache-write-hit" in json.loads(capsys.readouterr().out)["reason"]
    assert len(calls) == 1


def _router(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    from command_center import config  # pylint: disable=import-outside-toplevel

    cfg = config.Config(llm_custom_command=command)
    monkeypatch.setattr(config, "load_config", lambda: cfg)


_SUPPLEMENT = {
    "current_state": "parser half done",
    "decisions": "keep the cache",
    "first_steps": "run the tests",
}


def _stored_text(transfer_id_of: str = SID) -> tuple[str, Any]:
    with Store() as store:
        (transfer,) = store.transfers_of(transfer_id_of)
    return Path(transfer.handoff_path).read_text(encoding="utf-8"), transfer


def test_capped_start_writes_the_handoff_through_the_router(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    purpose = tmp_path / "purpose.txt"
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(_SUPPLEMENT), encoding="utf-8")
    _router(monkeypatch, f"printenv CCC_LLM_PURPOSE > {purpose}; cat {answer}")
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert purpose.read_text(encoding="utf-8").strip() == "handoff-summary"
    stored, transfer = _stored_text()
    assert transfer.capped and transfer.state == "finalized" and transfer.facts_snapshot
    found = handoff_doc.sections(stored)
    assert "parser half done" in found["current state"]
    assert found["first steps"] == "run the tests"
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    with Store() as store:
        job = store.get(transfer.target_session)
        source = store.get(SID)
    assert job is not None and job.no_codex
    assert source is not None and source.handed_off_to == transfer.target_session
    assert not source.close_requested_at  # a capped tab has no Stop chain to close it
    assert harness.launches == [transfer.target_session]


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ("exec sleep 5", "unset or failed"),
        ("echo hello", "not JSON"),
        ("", "unset or failed"),
        (
            'echo \'{"current_state": "x", "decisions": "y", "first_steps": "z", "more": "q"}\'',
            "unknown keys",
        ),
        (
            'echo \'{"current_state": "## First steps", "decisions": "y", "first_steps": "z"}\'',
            "heading",
        ),
    ],
)
def test_capped_start_falls_back_to_facts_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, command: str, why: str
) -> None:
    from command_center import config, handoff_capped  # pylint: disable=C0415

    monkeypatch.setattr(handoff_capped, "SUMMARY_TIMEOUT_SEC", 1)
    _router(monkeypatch, command)
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert "relaying facts-only instead" in log and why in log
    stored, transfer = _stored_text()
    assert transfer.state == "finalized" and transfer.facts_snapshot
    assert handoff_capped.EMERGENCY_BANNER in stored
    assert handoff_doc.validate(stored).ok
    assert harness.launches == [transfer.target_session]


def test_facts_only_start_runs_no_model_and_no_router(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import handoff_capped  # pylint: disable=C0415

    def boom(_prompt: str) -> str:
        raise AssertionError("--facts-only must not call the router")

    monkeypatch.setattr(handoff_capped, "summarize", boom)
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    stored, transfer = _stored_text()
    found = handoff_doc.sections(stored)
    assert handoff_capped.EMERGENCY_BANNER in found["current state"]
    assert "predecessor transcript" in found["current state"].lower()
    assert "accept" in found["first steps"]
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    assert handoff_doc.validate(stored).ok and transfer.state == "finalized"
    assert harness.launches == [transfer.target_session]


def test_facts_only_start_fits_a_big_snapshot(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1835: an oversized snapshot is cut to fit, never refused for its size."""
    import bigsnap  # pylint: disable=import-outside-toplevel,import-error

    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

    doc = bigsnap.big_snapshot(held=200, title_bytes=200)
    doc["session_id"] = SID
    monkeypatch.setattr(handoff_facts, "collect", lambda *_a, **_k: doc)
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert "refused" not in capsys.readouterr().err
    stored, transfer = _stored_text()
    assert len(stored.encode()) <= handoff_doc.MAX_BYTES
    assert handoff_doc.validate(stored).ok and transfer.state == "finalized"
    assert harness.launches == [transfer.target_session]


def test_facts_only_refuses_a_file_or_capped(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("--facts-only") == 1
    assert "takes no -f/--file" in capsys.readouterr().err
    with Store() as store:
        assert store.transfers_of(SID) == []


class _Clock:
    """A fake clock: ``_sleep`` advances it and lets a test mutate the transcript."""

    def __init__(self, harness: _Harness, grow_until: int) -> None:
        self.harness, self.grow_until, self.slept = harness, grow_until, 0
        self.transcript = harness.tmp / "clean.jsonl"

    def sleep(self, seconds: float) -> None:
        self.harness._sleep(seconds)  # pylint: disable=protected-access  # the accepting tab
        self.slept += 1
        if self.slept <= self.grow_until:  # the transcript keeps changing: not still
            with self.transcript.open("a", encoding="utf-8") as handle:
                handle.write("{}\n")


def test_await_idle_with_a_busy_session_exits_without_a_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _Clock(harness, grow_until=10**6)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    argv = ["continue-session", "start", "--facts-only", "--await-idle", "-A", "private", "-s", SID]
    assert cli.main(argv) == 1
    assert "not provably idle" in capsys.readouterr().err
    assert clock.slept == continue_session.IDLE_WAIT_SEC // continue_session.IDLE_POLL_SEC
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_await_idle_proceeds_once_the_transcript_is_still(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(harness, grow_until=3)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    argv = ["continue-session", "start", "--facts-only", "--await-idle", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    still = continue_session.IDLE_STABLE_SEC // continue_session.IDLE_POLL_SEC
    assert clock.slept >= 3 + still
    assert len(harness.launches) == 1


def _outside(*extra: str) -> list[str]:
    """``start -X -s SID`` from a shell that is not the source session (tp#1722)."""
    return ["continue-session", "start", "--facts-only", "-A", "private", "-X", *extra]


def test_outside_without_x_names_the_flag(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 1
    assert "not from another shell" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_opens_the_transfer_of_an_idle_live_source(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    assert cli.main(_outside("-s", SID)) == 0
    assert clock.slept >= continue_session.IDLE_STABLE_SEC // continue_session.IDLE_POLL_SEC
    assert len(harness.launches) == 1
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        assert transfer.target_session == harness.launches[0]


def test_outside_resolves_from_the_registry_and_ignores_the_env(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    del harness
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)  # even the source's own env: outside
    adapter = continue_session._adapter()  # noqa: SLF001
    with Store() as store:
        src = continue_session.resolve_source(adapter, store, SID, outside=True)
        assert continue_session.resolve_source(adapter, store, None, outside=True) is None
    assert src is not None and not src.inside
    assert src.config_dir == "/cfg/work" and src.pid == 4242 and src.cwd == "/repo"
    assert src.ignore == frozenset()


def test_outside_with_x_on_a_busy_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    clock = _Clock(harness, grow_until=10**6)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    assert cli.main(_outside("-s", SID)) == 1
    assert "not provably idle" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_on_a_closed_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    adapter = continue_session._adapter()  # noqa: SLF001
    monkeypatch.setattr(adapter, "discover", list)  # no live process: pid 0
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    assert cli.main(_outside("-s", SID)) == 1
    assert "not a live session" in capsys.readouterr().err
    assert clock.slept == 0  # refused at once, no idle wait
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_skips_only_the_inside_check_in_preflight(harness: _Harness) -> None:
    del harness
    src = continue_session.Source(session_id=SID, pid=0, config_dir="/cfg/work", cwd="/repo")
    adapter = continue_session._adapter()  # noqa: SLF001
    with Store() as store, pytest.raises(continue_session.StartRefused, match="not a live"):
        continue_session._preflight(  # noqa: SLF001
            adapter, store, src, "private", outside=True
        )
    with Store() as store, pytest.raises(continue_session.StartRefused, match="inside the"):
        continue_session._preflight(adapter, store, src, "private")  # noqa: SLF001


def test_outside_without_session_is_a_usage_error(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)  # the env never stands in for -s
    assert cli.main(_outside()) == 2
    assert "-X/--outside requires -s/--session" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_help_lists_outside(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-X, --outside" in out and "start -X -s" in out


def test_llm_routing_lists_the_handoff_summary_purpose() -> None:
    from command_center import config, llmrouting  # pylint: disable=import-outside-toplevel

    assert "handoff-summary" in llmrouting.PURPOSES
    rows = llmrouting.rows(config.Config(llm_custom_command="ai prompt"))
    assert any(row.purpose == "handoff-summary" and row.enabled for row in rows)


def test_dry_run_never_writes_trust(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import accounts  # pylint: disable=import-outside-toplevel

    def boom(*_a: object) -> bool:
        raise AssertionError("dry run must not write the trust flag")

    monkeypatch.setattr(accounts, "ensure_trusted", boom)
    assert harness.start("-n") == 0


# ------------------------------------------------- a failed required facts provider (tp#1520)


def _failing_required(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: str) -> Path:
    """Configure ONE required provider that exits 1 and counts its runs in a file."""
    import sys  # pylint: disable=import-outside-toplevel

    from command_center import config  # pylint: disable=import-outside-toplevel

    counter = tmp_path / "provider-runs.txt"
    script = tmp_path / "failing_provider.py"
    script.write_text(
        f"import sys\nopen({str(counter)!r}, 'a', encoding='utf-8').write('x')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    spec: dict[str, object] = {
        "argv": [sys.executable, str(script)],
        "name": "req",
        "failure_section": "tp ownership",
        **extra,
    }
    cfg = config.Config(handoff_facts=[spec])
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    return counter


_LOUD = "⚠ required facts provider req failed (exit 1): the handoff marks its section UNKNOWN"


def test_facts_only_dry_run_with_a_failed_required_provider_says_so(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    del harness  # the fixture sets up the accounts and the session
    _failing_required(monkeypatch, tmp_path)
    argv = ["continue-session", "start", "--facts-only", "-n", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0  # D4: the relay is never blocked
    assert _LOUD in capsys.readouterr().err


def test_a_retry_reuses_the_frozen_unknown_and_still_says_so(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel

    counter = _failing_required(monkeypatch, tmp_path)
    harness.accept_on_sleep = False
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID, "-w", "0"]
    assert cli.main(argv) == continue_session.EXIT_WAITING
    capsys.readouterr()
    with Store() as store:
        (first,) = store.transfers_of(SID)
    assert first.state in ("prepared", "opened") and first.facts_snapshot
    stored = continue_session._stored_snapshot(  # pylint: disable=protected-access
        SID, first.facts_snapshot
    )
    assert continue_session._failed_required(stored) == [  # pylint: disable=protected-access
        ("req", "exit 1")
    ]
    assert counter.read_text(encoding="utf-8") == "x"  # the provider ran once, at the start

    def _no_recollection(*_a: object, **_k: object) -> None:
        raise AssertionError("a retry must reuse the stored snapshot, not collect again")

    monkeypatch.setattr(handoff_facts, "collect", _no_recollection)
    assert cli.main(argv) == continue_session.EXIT_WAITING
    assert _LOUD in capsys.readouterr().err
    assert counter.read_text(encoding="utf-8") == "x"


def test_capped_start_with_a_failed_required_provider_logs_and_notifies(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from command_center import handoff_capped  # pylint: disable=import-outside-toplevel

    _failing_required(monkeypatch, tmp_path)  # no llm_custom_command: facts-only fallback
    logged: list[str] = []
    notified: list[str] = []
    monkeypatch.setattr(handoff_capped, "log_event", lambda _sid, detail: logged.append(detail))
    monkeypatch.setattr(handoff_capped, "notify_failure", notified.append)
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert _LOUD in logged and _LOUD in notified
    assert len(harness.launches) == 1


# ------------------------------------------- accept retries a refusing hook (tp#1521)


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


def _failure(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.failure


def test_accept_retry_a_refusing_hook_until_it_succeeds(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=2)
    _hooks(monkeypatch, [hook], window=60)
    during: list[str] = []
    real_sleep = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        during.append(_failure(tid))
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    err = capsys.readouterr().err
    assert _runs(counter) == 3 and _state(tid) == "finalized"
    assert err.count("waiting: handoff hook failed") == 2 and "attempt 1 of at most 4" in err
    assert during[0].startswith("hook (retrying 1): flaky.sh: exit 1")  # test 7
    assert during[1].startswith("hook (retrying 2):")
    assert _failure(tid) == ""


def test_accept_retry_starts_no_attempt_past_the_window_and_bounds_each_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "slow.sh", "exit 1\n")], window=60)
    timeouts: list[float] = []

    def _bounded(_argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        timeouts.append(timeout)
        harness.clock += 25  # each run takes 25 s of the window
        return 1, b"", b"refused\n"

    monkeypatch.setattr(continue_session, "run_bounded", _bounded)
    assert cli.main(["continue-session", "accept", tid]) == 1
    # attempt 1 at 0 s (full timeout), ends at 25; 25 + 10 + 20 <= 60: attempt 2 at 35 with
    # the 25 s left; it ends at 60, no room for a third
    assert timeouts == [continue_session.HOOK_TIMEOUT_SEC, 25]
    assert _state(tid) == "opened"


def _timing_out(harness: _Harness, calls: list[float], succeed_on: int | None = None) -> Any:
    """A fake ``run_bounded``: every run takes its whole budget on the fake clock and times
    out, except run number *succeed_on* (1-based), which answers ``{"ok": true}`` at once."""
    import subprocess  # pylint: disable=import-outside-toplevel

    def _bounded(argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        calls.append(timeout)
        if len(calls) == succeed_on:
            return 0, b'{"ok": true}', b""
        harness.clock += timeout
        raise subprocess.TimeoutExpired(argv, timeout)

    return _bounded


def test_accept_retry_retries_a_timeout_until_the_hook_answers(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#1805: under load the idempotent hook timed out and accept gave up after one run;
    now a timeout is retried within the window and the transfer is accepted."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "slow.sh", "exit 0\n")])  # the defaults
    calls: list[float] = []
    monkeypatch.setattr(continue_session, "run_bounded", _timing_out(harness, calls, 2))
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    err = capsys.readouterr().err
    assert calls == [180, 180]
    assert "waiting: handoff hook failed (slow.sh: timed out after 180s); retrying in 10s" in err
    assert _state(tid) == "finalized" and _failure(tid) == ""
    assert harness.left_background == 1  # accept left darwin background before the hook


def test_accept_retry_bounds_timeouts_by_the_window_and_names_attempts(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defaults (180 s per run, 420 s window): runs at 0, 190 and 390 s; the third gets the
    30 s left; the next wait (40 s) no longer fits, so accept stops at the window."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "hang.sh", "exit 0\n")])
    calls: list[float] = []
    monkeypatch.setattr(continue_session, "run_bounded", _timing_out(harness, calls))
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert calls == [180, 180, 30] and harness.clock == 420
    assert "handoff hook failed after 3 attempts in 420s" in err
    assert "still opened" in err and "run accept again" in err
    assert _failure(tid).startswith("hook: hang.sh: timed out")
    assert _state(tid) == "opened"


def test_accept_retry_backs_off_and_caps_the_attempts(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A quick refusal: waits of 10, 20 and 40 s, then attempt 4 is the last one."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "no.sh", "exit 1\n")])
    waits: list[float] = []
    real_sleep = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        waits.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    monkeypatch.setattr(continue_session, "run_bounded", lambda _a, _t: (1, b"", b"refused\n"))
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert waits == [10, 20, 40]
    assert _state(tid) == "opened"


def test_accept_retry_timeout_and_window_are_clamped(tmp_path: Path) -> None:
    from command_center import config  # pylint: disable=import-outside-toplevel

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        "accept_hook_timeout_sec = 9999\naccept_hook_retry_sec = 9999\n", encoding="utf-8"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "app_home", lambda: home)
        config.invalidate_config_cache()
        cfg = config.load_config()
        config.invalidate_config_cache()
    assert (cfg.accept_hook_timeout_sec, cfg.accept_hook_retry_sec) == (480, 480)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_leave_darwin_background_runs_only_on_macos(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """accept's QoS step: setpriority + ``taskpolicy -B -p <own pid>``; no-op elsewhere."""
    import subprocess  # pylint: disable=import-outside-toplevel

    prio: list[tuple[int, int, int]] = []
    runs: list[list[str]] = []

    def _setpriority(which: int, who: int, value: int) -> None:
        prio.append((which, who, value))
        raise OSError("not permitted")  # a refusal never escapes

    def _run(argv: list[str], **_kw: Any) -> Any:
        runs.append(argv)
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(continue_session.sys, "platform", platform)
    monkeypatch.setattr(continue_session.os, "setpriority", _setpriority, raising=False)
    monkeypatch.setattr(subprocess, "run", _run)
    continue_session.leave_darwin_background()
    if platform == "darwin":
        assert prio == [(4, 0, 0)]
        assert runs == [["/usr/sbin/taskpolicy", "-B", "-p", str(continue_session.os.getpid())]]
    else:
        assert not prio and not runs


@pytest.mark.parametrize(("to_state", "code"), [("failed", 1), ("accepted", 0)])
def test_accept_retry_stops_when_the_transfer_moved_during_the_wait(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    to_state: str,
    code: int,
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=5)
    _hooks(monkeypatch, [hook], window=60)

    def _sleep(_seconds: float) -> None:
        with Store() as store:
            assert store.transition_transfer(tid, to_state, 1, failure="gone")

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == code
    out = capsys.readouterr()
    assert _runs(counter) == 1  # no hook ran after the move
    if to_state == "accepted":
        assert "already accepted" in out.out
    else:
        assert f"transfer {tid} is failed" in out.err


def test_accept_retry_reruns_accept_prepare_and_stops_on_a_fresh_delivery(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time  # pylint: disable=import-outside-toplevel

    gid = _arm_await(SID)
    event: dict[str, Any] = {"event_id": "e", "payload": "{}", "remote_epoch": 1, "watermark": "w"}
    stale = int(time.time()) - 15 * 60  # a delivery the first attempt may reclaim
    with Store() as store:
        src = store.lease_due_sources(1_800_000_120)[0][0]
        token = store.fire_group(gid, src.id, src.lease_token, now=1_800_000_120, **event)
        assert token and store.mark_delivering(gid, token, stale)
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=1)
    _hooks(monkeypatch, [hook], window=60)

    def _sleep(_seconds: float) -> None:  # the old session's delivery is live again mid-wait
        with Store() as store:
            store.conn.execute(
                "UPDATE await_groups SET state = 'delivering', updated_at = ? WHERE id = ?",
                (int(time.time()), gid),
            )
            store.conn.commit()

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"await group {gid} is being delivered" in capsys.readouterr().err
    assert _runs(counter) == 1 and _state(tid) == "opened"
    assert (_group(gid).state, _group(gid).session_id) == ("delivering", SID)  # no rebind


def test_accept_retry_window_zero_keeps_one_run(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=1)
    _hooks(monkeypatch, [hook], window=0)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert _runs(counter) == 1 and "waiting:" not in err and "after 1 attempt" in err
    assert _state(tid) == "opened"


def test_accept_retry_reruns_the_whole_hook_list(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    first, first_count = _counting_hook(tmp_path, "first.sh", fail_runs=0)
    second, second_count = _counting_hook(tmp_path, "second.sh", fail_runs=1)
    _hooks(monkeypatch, [first], [second], window=60)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert (_runs(first_count), _runs(second_count)) == (2, 2)
    assert _state(tid) == "finalized"


def test_accept_retry_preamble_allows_one_more_accept() -> None:
    transfer = type(
        "T", (), {"source_session": "s", "transfer_id": "t1", "handoff_path": "/h.md"}
    )()
    text = continue_session.preamble(transfer, "private", "")
    flat = " ".join(text.split())
    assert "accept already retries a refusing or timed-out hook" in flat
    assert (
        "if it still fails and the error says the transfer is still opened, run accept "
        "once more; stop and report on any other failure" in flat
    )
    assert "pass the Bash tool timeout 600000" in flat


def test_accept_retry_integration_with_a_stub_executable(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real ``run_hook`` path: a stub exits 1 until the marker the wait creates exists."""
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    marker = tmp_path / "source-is-running-start"
    stub = _script(
        tmp_path,
        "tp-stub",
        f'[ -e {marker} ] || {{ echo "session is working" >&2; exit 1; }}\n'
        "echo '{\"ok\": true}'\n",
    )
    _hooks(monkeypatch, [stub, "handoff", "-S", "{old}", "--to", "{new}", "-j"])  # default window
    real_sleep = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        marker.touch()  # the source's re-run `start` is back
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    assert continue_session.cmd_accept(type("A", (), {"transfer": tid, "json": False})()) == 0
    assert _state(tid) == "finalized"


# ------------------------------------------------ tp#2172 C4: no size refusals (D1, D2)


def test_compose_facts_overflow_rest_sidecar(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """D2: facts that overflow every cut tier beside a model-written part are never refused:
    the lowest-priority records go to a 0600 ``<transfer>.facts-rest.md`` written by
    ``_drive`` next to the handoff, named by the document and the preamble."""
    import bigsnap  # pylint: disable=import-outside-toplevel,import-error

    from command_center import handoff_facts  # pylint: disable=import-outside-toplevel
    from command_center.handoff_facts import rec  # pylint: disable=import-outside-toplevel

    doc = bigsnap.big_snapshot()
    doc["session_id"] = SID
    doc["facts"] += [
        rec(
            "question",
            f"question:{900 + n}:1",
            "Open items and questions",
            3,
            tp_id=900 + n,
            source="ask",
            detail=f"OVERFLOW-{n} " + "o" * 300,
        )
        for n in range(150)
    ]
    monkeypatch.setattr(handoff_facts, "collect", lambda *_a, **_k: doc)
    harness.file.write_text(_model_file(), encoding="utf-8")
    assert harness.start() == 0
    err = capsys.readouterr().err
    stored, transfer = _stored_text()
    assert len(stored.encode("utf-8")) <= handoff_doc.MAX_BYTES
    assert "moved out for size to the facts-rest file named in the preamble" in stored
    rest = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.facts-rest.md")
    assert oct(rest.stat().st_mode & 0o777) == "0o600"
    moved = rest.read_text(encoding="utf-8")
    assert "OVERFLOW-" in moved and "QUESTION-0" in stored  # priority 0 stays, 3 moves
    assert f"note: fact records moved out for size: {rest}" in err
    with Store() as store:
        job = store.get(transfer.target_session)
    assert job is not None and f"listed at {rest}" in " ".join((job.prompt or "").split())
    assert not rest.with_name(f"{transfer.transfer_id}.model-full.md").exists()


@pytest.mark.parametrize("flag", ["--facts-only", "--capped"])
def test_facts_only_and_capped_unchanged(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str
) -> None:
    """D1 touches only ``start -f``: the generated paths never call ``fit_model_part``,
    write no model sidecar and carry no ``continued`` marker."""
    del harness

    def boom(_raw: object) -> tuple[str, str]:
        raise AssertionError("a generated model part is never fitted by fit_model_part")

    monkeypatch.setattr(handoff_doc, "fit_model_part", boom)
    if flag == "--capped":
        answer = tmp_path / "answer.json"
        answer.write_text(json.dumps(_SUPPLEMENT), encoding="utf-8")
        _router(monkeypatch, f"cat {answer}")
    assert cli.main(["continue-session", "start", flag, "-A", "private", "-s", SID]) == 0
    stored, transfer = _stored_text()
    assert handoff_doc.CONTINUED not in stored and transfer.state == "finalized"
    assert transfer.capped == (flag == "--capped")
    assert ("parser half done" in stored) == (flag == "--capped")
    assert not list(Path(transfer.handoff_path).parent.glob("*.model-full.md"))


# ------------------------------------------------- tp#2330: the relay keeps the source model


def _source_model(model: str) -> None:
    with Store() as store:
        store.update_fields(SID, model=model)


def _successor_argv(monkeypatch: pytest.MonkeyPatch, target: str) -> list[str]:
    """The argv the successor's tab would exec (``ccc start-job`` on the draft)."""
    monkeypatch.setenv("CCC_INTERNAL", "1")  # no detached ccc spawn
    monkeypatch.setattr(cli, "_start_job_trust_refusal", lambda *_a, **_k: "")
    seen: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        seen["argv"] = list(argv)
        raise SystemExit(0)

    monkeypatch.setattr(cli.os, "execvp", _capture)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=target))
    return seen["argv"]


def _model_flag(argv: list[str]) -> str:
    return argv[argv.index("--model") + 1]


@pytest.mark.parametrize("observed", ["fable-5.2", "claude-fable-5-2"])
def test_a_fable_source_hands_over_to_a_fable_successor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, observed: str
) -> None:
    """The observed model (ccc label or a raw id stored before ccc knew it) is kept."""
    _source_model(observed)
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "fable-5.2" and job.llm_exec == "fable-5.2"
    assert _model_flag(_successor_argv(monkeypatch, target)) == "claude-fable-5-2"


def test_an_outside_relay_of_a_fable_source_stays_on_fable(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``start -X`` resolves the source from the store and keeps its model too."""
    _source_model("fable-5.2")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_sleep", _Clock(harness, grow_until=0).sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    assert cli.main(_outside("-s", SID)) == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "fable-5.2" and job.llm_exec == "fable-5.2"
    assert _model_flag(_successor_argv(monkeypatch, target)) == "claude-fable-5-2"


def test_a_fable_dry_run_shows_the_fable_model(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    _source_model("fable-5.2")
    assert harness.start("-n", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert _model_flag(data["argv"]) == "claude-fable-5-2"
    assert data["snapshot"]["llm_overseer"] == "fable-5.2"


@pytest.mark.parametrize("observed", ["claude-brand-new-9", "nova-12.5-preview"])
def test_an_unknown_source_model_passes_through_unchanged(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    observed: str,
) -> None:
    """tp#2335: a model ccc has no row for is kept as its raw id, with no fallback notice."""
    _source_model(observed)
    assert harness.start() == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == observed and job.llm_exec == observed
    assert _model_flag(_successor_argv(monkeypatch, target)) == observed


def test_an_outside_relay_of_an_unknown_source_model_keeps_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``start -X`` carries a raw id through to the successor's argv as well (tp#2335)."""
    _source_model("claude-brand-new-9")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_sleep", _Clock(harness, grow_until=0).sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    assert cli.main(_outside("-s", SID)) == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "claude-brand-new-9"
    assert job.llm_exec == "claude-brand-new-9"
    assert _model_flag(_successor_argv(monkeypatch, target)) == "claude-brand-new-9"


def test_a_retired_1m_source_model_is_replaced_silently(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2036: a source observed on the retired 1M id maps to opus-4.8, no notice."""
    assert continue_session._job_model("claude-opus-4-8[1m]", None) == "opus-4.8"  # noqa: SLF001  # pylint: disable=protected-access
    continue_session._notice_unknown_model("claude-opus-4-8[1m]", "opus-4.8", "opus-4.8")  # noqa: SLF001  # pylint: disable=protected-access
    assert capsys.readouterr().err == ""


def test_a_synthetic_source_model_falls_back_with_a_notice(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-token observation (``<synthetic>``) is no model id: the default, said once."""
    _source_model("<synthetic>")
    assert harness.start() == 0
    err = capsys.readouterr().err
    assert "source model '<synthetic>' is not a model id; the successor runs on opus-5.5" in err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "opus-5.5" and job.llm_exec == "opus-5.5"


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (("haiku-4.5", "haiku-4.5"), ("haiku-4.5", "haiku-4.5")),  # tp#2339: not the default
        (("haiku-4.5", "sonnet-5"), ("haiku-4.5", "sonnet-5")),  # each role keeps its own
        (("opus-5", "opus-5"), ("opus-5.5", "opus-5.5")),  # a retired row model: its replacement
        (("opus-5.5", "opus-5.5"), ("opus-5.5", "opus-5.5")),  # a default row stays the default
    ],
)
def test_an_unobserved_source_model_falls_back_to_the_source_row(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    row: tuple[str, str],
    expected: tuple[str, str],
) -> None:
    """tp#2339: no observed model → the source row's llm_overseer/llm_exec, before the default."""
    with Store() as store:
        store.update_fields(SID, model="", llm_overseer=row[0], llm_exec=row[1])
    assert harness.start() == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and (job.llm_overseer, job.llm_exec) == expected


def test_an_observed_source_model_wins_over_the_source_row(harness: _Harness) -> None:
    """tp#2339: the row's job config is only the fallback; an observed model still wins."""
    with Store() as store:
        store.update_fields(SID, model="fable-5.2", llm_overseer="haiku-4.5", llm_exec="haiku-4.5")
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "fable-5.2" and job.llm_exec == "fable-5.2"


def _split_row() -> None:
    with Store() as store:
        store.update_fields(SID, model="sonnet-5", llm_overseer="sonnet-5", llm_exec="haiku-4.5")


def test_a_split_source_row_keeps_its_executor(harness: _Harness) -> None:
    """tp#1513: overseer sonnet / executor haiku survives an observed model."""
    _split_row()
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and (job.llm_overseer, job.llm_exec) == ("sonnet-5", "haiku-4.5")


def test_an_explicit_executor_wins_over_the_split(harness: _Harness) -> None:
    """tp#1513: -E still overrides the configured split."""
    _split_row()
    assert harness.start("-E", "opus-5.5") == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and (job.llm_overseer, job.llm_exec) == ("sonnet-5", "opus-5.5")


def test_an_explicit_overseer_sets_both_despite_the_split(harness: _Harness) -> None:
    """tp#1513: -O sets both roles even on a split row."""
    _split_row()
    assert harness.start("-O", "fable-5.2") == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and (job.llm_overseer, job.llm_exec) == ("fable-5.2", "fable-5.2")


def _model_transcript(harness: _Harness, *models: str) -> None:
    """Point the source transcript at one assistant record per model (the last one wins)."""
    path = harness.tmp / "models.jsonl"
    lines = [
        json.dumps({"type": "assistant", "message": {"model": model, "content": "x"}})
        for model in models
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    harness.adapter.transcript = path


def test_the_transcript_model_reaches_a_facts_only_successor(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1513: a row that has not persisted its model still relays the transcript's one."""
    _source_model("")
    _model_transcript(harness, "claude-haiku-5-5")
    assert cli.main(["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]) == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == job.llm_exec == "claude-haiku-5-5"
    assert _model_flag(_successor_argv(monkeypatch, target)) == "claude-haiku-5-5"


def test_the_transcript_model_wins_over_the_store(harness: _Harness) -> None:
    """tp#1513: a `/model` switch since the last pass: the transcript is the fresher fact."""
    _source_model("fable-5.2")
    _model_transcript(harness, "claude-haiku-5-5")
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "claude-haiku-5-5"


def test_an_unreadable_transcript_keeps_the_stored_model(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1513: a read failure is not "no model": the stored value stays."""

    def boom(_path: Path) -> str:
        raise OSError("unreadable")

    _source_model("fable-5.2")
    monkeypatch.setattr(claude_adapter, "last_model_in_file", boom)
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "fable-5.2"


def test_a_synthetic_only_transcript_keeps_the_stored_model(harness: _Harness) -> None:
    """tp#1513: ``<synthetic>`` records are no observation; the stored value stays."""
    _source_model("fable-5.2")
    _model_transcript(harness, "<synthetic>")
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "fable-5.2"


def test_an_outside_relay_keeps_the_transcript_model(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1513: ``start -X`` reads the same transcript model."""
    _source_model("")
    _model_transcript(harness, "claude-haiku-5-5")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_sleep", _Clock(harness, grow_until=0).sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    assert cli.main(_outside("-s", SID)) == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == job.llm_exec == "claude-haiku-5-5"


def test_a_retired_transcript_model_maps_to_its_replacement(harness: _Harness) -> None:
    """tp#1513 + tp#2032: a transcript's ``claude-opus-5`` relays as ``opus-5.5``."""
    _source_model("")
    _model_transcript(harness, "claude-opus-5")
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "opus-5.5"


def test_state_json_reports_the_transcript_model(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1513: ``state -j`` carries the transcript's model, not the stale stored one."""
    _source_model("fable-5.2")
    _model_transcript(harness, "claude-haiku-5-5")
    assert cli.main(["continue-session", "state", "-s", SID, "-j"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "claude-haiku-5-5"


@pytest.mark.parametrize(
    ("explicit", "model_id"),
    [("sonnet-5", "claude-sonnet-5"), ("claude-brand-new-9", "claude-brand-new-9")],
)
def test_an_explicit_overseer_wins_over_the_source_model(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit: str,
    model_id: str,
) -> None:
    _source_model("fable-5.2")
    assert harness.start("-O", explicit) == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == explicit and job.llm_exec == explicit
    assert _model_flag(_successor_argv(monkeypatch, target)) == model_id


def test_an_explicit_non_token_model_is_refused() -> None:
    with pytest.raises(continue_session.StartRefused, match="unknown model"):
        continue_session._job_model("fable-5.2", "<synthetic>")  # noqa: SLF001  # pylint: disable=protected-access


@pytest.mark.parametrize(
    ("observed", "explicit", "expected"),
    [
        ("fable-5.2", None, "fable-5.2"),
        ("claude-fable-5-2", None, "fable-5.2"),
        ("claude-haiku-4-5-20251001", None, "haiku-4.5"),  # a raw known id maps too
        ("opus-5.5", None, "opus-5.5"),
        ("", None, "opus-5.5"),  # nothing observed: the default
        ("claude-brand-new-9", None, "claude-brand-new-9"),  # tp#2335: raw id kept
        ("nova-12.5-preview", None, "nova-12.5-preview"),
        ("<synthetic>", None, "opus-5.5"),  # no model id: the default
        ("opus-5", None, "opus-5.5"),  # retired: its replacement
        ("claude-opus-5", None, "opus-5.5"),
        ("claude-opus-4-8[1m]", None, "opus-4.8"),  # tp#2036: retired 1M id
        ("fable-5.2", "haiku-4.5", "haiku-4.5"),  # -O/-E wins
        ("fable-5.2", "claude-brand-new-9", "claude-brand-new-9"),
        ("fable-5.2", "claude-sonnet-5", "sonnet-5"),  # a known raw id maps to its label
    ],
)
def test_job_model_resolution(observed: str, explicit: str | None, expected: str) -> None:
    assert continue_session._job_model(observed, explicit) == expected  # noqa: SLF001  # pylint: disable=protected-access


@pytest.mark.parametrize(
    ("observed", "explicit", "configured", "expected"),
    [
        ("", None, "haiku-4.5", "haiku-4.5"),  # tp#2339: nothing observed → the row's model
        ("", None, "claude-haiku-4-5-20251001", "haiku-4.5"),
        ("", None, "opus-5", "opus-5.5"),  # a retired row model: its replacement
        ("", None, "", "opus-5.5"),  # no row model either: the default
        ("fable-5.2", None, "haiku-4.5", "fable-5.2"),  # an observed model wins
        ("<synthetic>", None, "haiku-4.5", "opus-5.5"),  # non-token observed: the default
        ("", "sonnet-5", "haiku-4.5", "sonnet-5"),  # -O/-E wins over the row
    ],
)
def test_job_model_falls_back_to_the_configured_model(
    observed: str, explicit: str | None, configured: str, expected: str
) -> None:
    got = continue_session._job_model(observed, explicit, configured)  # noqa: SLF001  # pylint: disable=protected-access
    assert got == expected


# ------------------------------------------- tp#2172 C8: own chain, final veto re-drains

_OWN_SHELL = 58721  # the Bash-tool shell `start` runs in (2026-11-18 23:24:27Z)
_OWN_SHELL_ARGV = (
    "/bin/zsh -c source /home/user/.claude/shell-snapshots/snapshot-zsh-1.sh 2>/dev/null"
    " || true && eval 'ccc continue-session start -A private -f h.md' < /dev/null"
)


def test_c8_start_excludes_its_own_shell_after_a_failed_ancestry_read(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ps`` failed while ``resolve_source`` built the ancestry ({getpid} alone), and the
    preflight listed the caller's own shell as an untracked shell. The final check now
    rebuilds the chain when it lacks the session pid."""
    from command_center import snapshot, terminal  # pylint: disable=import-outside-toplevel

    me = os.getpid()
    rows = {
        me: snapshot.PsRow(_OWN_SHELL, "ttys001", "S", "ccc continue-session start"),
        _OWN_SHELL: snapshot.PsRow(4242, "ttys001", "S", _OWN_SHELL_ARGV),
        4242: snapshot.PsRow(1, "ttys001", "S", "claude"),
    }
    reads: list[dict[int, Any]] = [snapshot.PsTimedOut(), snapshot.PsTimedOut()]
    monkeypatch.setattr(terminal, "ps_table", lambda: reads.pop(0) if reads else dict(rows))
    tree = {4242: [(_OWN_SHELL, _OWN_SHELL_ARGV)], _OWN_SHELL: [(me, "ccc")]}
    scans: list[dict[int, list[tuple[int, str]]]] = [snapshot.PsFailed()]
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: scans.pop(0) if scans else tree)
    assert harness.start() == 0
    assert "untracked shell" not in capsys.readouterr().err


@pytest.mark.parametrize(("drain", "code"), [("30", 0), ("0", 1)])
def test_c8_final_in_flight_veto_redrains_within_the_drain_budget(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    drain: str,
    code: int,
) -> None:
    """A shell that starts after ``-D``'s drain cleared vetoes the final check; with budget
    left the start drains again (the shell ends) and opens, with none it fails as before."""
    tree: dict[int, list[tuple[int, str]]] = {}
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: tree)
    real_inventory = continue_session.inventory
    real_compose = continue_session._compose  # pylint: disable=protected-access
    calls: list[bool] = []

    def _compose(*args: Any) -> Any:
        composed = real_compose(*args)
        tree[4242] = [(_OWN_SHELL, _OWN_SHELL_ARGV)]  # a shell starts after the drain
        return composed

    def _inventory(*args: Any) -> inflight.Inventory:
        inv = real_inventory(*args)
        calls.append(inv.clear)
        tree.clear()  # … and it is gone by the next poll
        return inv

    monkeypatch.setattr(continue_session, "_compose", _compose)
    monkeypatch.setattr(continue_session, "inventory", _inventory)
    assert harness.start("-D", drain) == code
    err = capsys.readouterr().err
    with Store() as store:
        transfers = store.transfers_of(SID)
    # the compose-time state read, then the final check that meets the shell
    if code == 0:
        assert "draining again" in err and calls == [True, False, True]
        assert transfers and transfers[0].state == "finalized"
    else:
        assert "work is still in flight" in err and calls == [True, False]
        assert transfers == [] and harness.launches == []


# ------------------------------- tp#2172 C9: an unreadable ps under load, the transcript decides

_REAL_CHILDREN_MAP = claude_adapter._children_map  # noqa: SLF001  # pylint: disable=protected-access


def _ps_times_out(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every ``ps`` read times out (V1 day 1: d475f00c, 22229e0c, 6c908c18, 5983da03)."""
    import subprocess  # pylint: disable=import-outside-toplevel

    real_run = subprocess.run
    timeouts: list[float] = []

    def _run(argv: Any, *args: Any, **kw: Any) -> Any:
        if isinstance(argv, list) and argv and argv[0] == "ps":
            timeouts.append(float(kw["timeout"]))
            raise subprocess.TimeoutExpired(argv, timeouts[-1])
        return real_run(argv, *args, **kw)  # pylint: disable=subprocess-run-check  # caller's

    monkeypatch.setattr(claude_adapter, "_children_map", _REAL_CHILDREN_MAP)
    monkeypatch.setattr(claude_adapter, "_PROC_CACHE", {"ts": 0.0, "map": {}, "failed_at": None})
    monkeypatch.setattr(claude_adapter.subprocess, "run", _run)
    return timeouts


def _pending_shell_transcript(tmp_path: Path) -> Path:
    """A transcript with a background Bash task that never reported back."""
    use = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "u-bsh1",
                    "name": "Bash",
                    "input": {"command": "pylint big", "run_in_background": True},
                }
            ],
        },
    }
    result = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "u-bsh1", "content": "…"}],
        },
        "toolUseResult": {"stdout": "", "stderr": "", "backgroundTaskId": "bsh1"},
    }
    path = tmp_path / "pending.jsonl"
    path.write_text(json.dumps(use) + "\n" + json.dumps(result) + "\n", encoding="utf-8")
    return path


def test_c9_unreadable_ps_through_the_drain_budget_with_a_clean_transcript_starts(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ps`` timed out on every read for the whole ``-D`` budget; the transcript shows no
    pending shell or agent and no process was seen: the start proceeds, with a note."""
    timeouts = _ps_times_out(monkeypatch)
    assert harness.start("-D", "0") == 0
    err = capsys.readouterr().err
    assert continue_session.PS_UNKNOWN_NOTE in err
    assert timeouts and set(timeouts) == {15.0}  # the veto's read: read_ps's timeout
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
    assert transfer.state == "finalized" and len(harness.launches) == 1


def test_c9_unreadable_ps_with_a_pending_shell_in_the_transcript_vetoes(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Same unreadable ``ps``, but the transcript has a background shell still pending."""
    _ps_times_out(monkeypatch)
    adapter = continue_session._adapter()  # noqa: SLF001  # pylint: disable=protected-access
    assert isinstance(adapter, _Adapter)
    adapter.transcript = _pending_shell_transcript(tmp_path)
    assert harness.start("-D", "0") == 1
    out = capsys.readouterr()
    assert "background task(s) not yet reported back: bsh1" in out.out
    assert continue_session.PS_UNKNOWN_NOTE not in out.err
    with Store() as store:
        assert store.transfers_of(SID) == []
    assert harness.launches == []


def test_c9_unreadable_ps_without_a_drain_still_refuses(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No ``-D``: C8's guarantee stands — an unreadable table is never read as idle."""
    _ps_times_out(monkeypatch)
    assert harness.start() == 1
    err = capsys.readouterr().err
    assert "process table could not be read" in err
    assert continue_session.PS_UNKNOWN_NOTE not in err
    with Store() as store:
        assert store.transfers_of(SID) == []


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


@pytest.mark.parametrize("race", ["after_verdict", "inside_withdraw"])
def test_withdraw_first_claim_after_never_started_keeps_waiting(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    race: str,
) -> None:
    """(a) the draft is claimed between the ``never-started`` poll and the abort: the
    transfer is never failed, no relaunch, the late successor's accept finalizes it."""
    claimed: list[str] = []
    results: list[bool] = []
    if race == "after_verdict":
        claimed = _claim_after_never_started(world, monkeypatch)
    else:
        results = _claim_inside_withdraw(monkeypatch)

    def script(w: _World) -> None:
        active = w.active()
        if active is not None and active.target_launched_at > 0:
            w.accept()  # the claimed successor accepts on the next poll

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and not transfer.failure
    assert world.harness.launches == [transfer.target_session]  # no relaunch
    assert world.harness.clock >= continue_session.LAUNCH_GRACE_S
    with Store() as store:
        job = store.get(transfer.target_session)
    assert job is not None and not job.draft and not job.archived
    assert (claimed, results) == (
        (["dead:never-started"], []) if race == "after_verdict" else ([], [False])
    )
    err = capsys.readouterr().err
    assert continue_session.ABORT_STARTED_PREFIX in err and "relaunched" not in err


def test_withdraw_first_never_claimed_fails_and_archives(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) never claimed: ``failed`` + archived as today — the withdraw runs BEFORE the CAS."""
    tid = _opened_transfer(harness)
    calls: list[str] = []
    real_withdraw, real_cas = Store.withdraw_draft, Store.transition_transfer

    def _withdraw(self: Store, session_id: str) -> bool:
        calls.append("withdraw")
        return real_withdraw(self, session_id)

    def _cas(self: Store, *args: Any, **kwargs: Any) -> bool:
        calls.append("cas")
        return real_cas(self, *args, **kwargs)

    monkeypatch.setattr(Store, "withdraw_draft", _withdraw)
    monkeypatch.setattr(Store, "transition_transfer", _cas)
    with Store() as store:
        code, message = continue_session.abort_transfer(
            store, tid, "successor dead: never-started", 5, never_started=True
        )
    assert code == 0 and message.startswith(continue_session.ABORT_PREFIX)
    assert "archived the never-started successor" in message
    assert calls == ["withdraw", "cas"]
    transfer = _transfer(tid)
    assert transfer.state == "failed"
    assert transfer.failure == "aborted: successor dead: never-started"
    row = _target_row(tid)
    assert row.archived and row.draft


def test_withdraw_first_user_abort_lost_withdraw_refuses(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(c) ``continue-session abort`` on a draft whose withdraw loses: exit 1, "successor
    started", nothing changed; a second abort gives up the now-started successor."""
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    real = Store.withdraw_draft
    results = _claim_inside_withdraw(monkeypatch)
    capsys.readouterr()
    assert _abort(tid, "-j") == 1
    data = json.loads(capsys.readouterr().out)
    assert results == [False]
    assert not data["ok"] and not data["changed"] and data["state"] == "opened"
    assert data["message"].startswith(continue_session.ABORT_STARTED_PREFIX)
    assert "NOT aborted" in data["message"] and f"abort {tid}` again" in data["next"]
    assert _transfer(tid).state == "opened" and _group(gid).transfer_id == tid
    row = _target_row(tid)
    assert not row.draft and not row.archived
    monkeypatch.setattr(Store, "withdraw_draft", real)
    assert _abort(tid) == 0  # the row is no longer a draft: aborted as before
    assert _transfer(tid).state == "failed" and not _target_row(tid).archived
    assert "was started and stays open" in capsys.readouterr().out


@pytest.mark.parametrize("race", ["before_read", "inside_withdraw"])
def test_withdraw_first_abort_transfer_never_started_race(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    """(c) the ``abort_transfer`` core with a ``never-started`` verdict: a claim before the
    abort reads the row, or inside its withdraw, refuses with exit 1 and changes nothing."""
    tid = _opened_transfer(harness)
    if race == "before_read":
        with Store() as store:
            assert store.claim_draft(_transfer(tid).target_session)
    else:
        _claim_inside_withdraw(monkeypatch)
    with Store() as store:
        code, message = continue_session.abort_transfer(
            store, tid, "sweep: successor dead: never-started", 5, never_started=True
        )
    assert code == 1 and message.startswith(continue_session.ABORT_STARTED_PREFIX)
    transfer = _transfer(tid)
    assert transfer.state == "opened" and not transfer.failure
    assert not _target_row(tid).archived


def _sweep_dead(tid: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """One daemon-sweep ``_abort_dead`` of *tid*, past the never-started grace, with no
    ``start`` alive: the sweep's report."""
    from command_center import handoff_sweep  # pylint: disable=import-outside-toplevel
    from command_center.daemon import DaemonReport  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(handoff_sweep, "_start_live", lambda *_a: False)
    transfer = _transfer(tid)
    now = transfer.opened_at + continue_session.LAUNCH_GRACE_S * 1000 + 1
    report = DaemonReport()
    with Store() as store:
        sweep = handoff_sweep._Pass(  # pylint: disable=protected-access
            store, {}, report, False, now, {}
        )
        handoff_sweep._abort_dead(  # pylint: disable=protected-access
            sweep, transfer, continue_session.SuccessorWatch()
        )
    return report


@pytest.mark.parametrize("race", ["after_verdict", "inside_withdraw", "never_claimed"])
def test_withdraw_first_daemon_sweep_race(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    """(c) the daemon sweep's never-started abort: a claim after its verdict or inside the
    withdraw leaves the transfer alone (no abort, no error); never claimed → failed +
    archived."""
    tid = _opened_transfer(harness)
    target = _transfer(tid).target_session
    if race == "after_verdict":
        real = continue_session.successor_state

        def _racing(*args: Any) -> str:
            verdict = real(*args)
            with Store() as store:
                store.claim_draft(target)
            return verdict

        monkeypatch.setattr(continue_session, "successor_state", _racing)
    elif race == "inside_withdraw":
        _claim_inside_withdraw(monkeypatch)
    report = _sweep_dead(tid, monkeypatch)
    assert not report.handoff_errors
    transfer = _transfer(tid)
    if race == "never_claimed":
        assert report.handoff_aborted == [tid]
        assert transfer.failure == "aborted: sweep: successor dead: never-started"
        assert transfer.state == "failed" and _target_row(tid).archived
        return
    assert not report.handoff_aborted
    assert transfer.state == "opened" and not transfer.failure
    row = _target_row(tid)
    assert not row.draft and not row.archived


@pytest.mark.parametrize("claimed", [True, False])
def test_withdraw_first_profile_refusal(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    claimed: bool,
) -> None:
    """(D2) the ``_checked_profile`` refusal of a ``prepared`` re-run: a lost withdraw (the
    draft was claimed) keeps waiting, never ``failed``; a won one fails as before, archived."""
    tid = _opened_transfer(harness)
    with Store() as store:  # a start that died before its launch left it prepared
        store.conn.execute(
            "UPDATE transfers SET state = 'prepared', launch_profile = 'gone' "
            "WHERE transfer_id = ?",
            (tid,),
        )
        store.conn.commit()
    real = continue_session._checked_profile  # pylint: disable=protected-access

    def _checked(profile: str) -> str:
        if profile == "gone":
            raise continue_session.StartRefused("launch profile 'gone' is unknown")
        return real(profile)

    monkeypatch.setattr(continue_session, "_checked_profile", _checked)
    if claimed:
        _claim_inside_withdraw(monkeypatch)
    capsys.readouterr()
    code = harness.start("-w", "0")
    transfer = _transfer(tid)
    row = _target_row(tid)
    err = capsys.readouterr().err
    if claimed:
        assert code == continue_session.EXIT_WAITING
        assert transfer.state == "prepared" and not transfer.failure
        assert not row.draft and not row.archived and "already claimed its draft" in err
    else:
        assert code == 1 and transfer.state == "failed"
        assert transfer.failure.startswith("launch: launch profile 'gone'")
        assert row.draft and row.archived
    assert len(harness.launches) == 1  # never relaunched


# ------------------------------------------------------------- start -P (tp#2877 B8)


class _Meter:
    """Per-account weekly readings (fresh, 30 s old) and a counting fake of the refresh."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time  # pylint: disable=import-outside-toplevel

        from command_center import usage  # pylint: disable=import-outside-toplevel

        self.usage = usage
        self.now = int(time.time())
        self.snaps: dict[str, Any] = {}
        self.fetched: list[str] = []
        monkeypatch.setattr(usage, "read_usage", self.snaps.get)
        monkeypatch.setattr(usage, "fetch_claude_usage", self._fetch)

    def _fetch(self, account: str, _now: int | None = None) -> Any:
        self.fetched.append(account)
        return self.snaps.get(account)

    def set(self, account: str, seven: float) -> None:
        self.snaps[account] = self.usage.Usage(
            captured_at=self.now - 30,
            five_hour=self.usage.Window(used_percentage=10.0, resets_at=self.now + 3600),
            seven_day=self.usage.Window(used_percentage=seven, resets_at=self.now + 3 * 86400),
        )


@pytest.fixture(name="meter")
def _meter(monkeypatch: pytest.MonkeyPatch) -> _Meter:
    return _Meter(monkeypatch)


def _start_pick(harness: _Harness, *extra: str) -> int:
    argv = ["continue-session", "start", "-A", "private", "-P", "-f", str(harness.file)]
    return cli.main([*argv, *extra])


def _pick_of(transfer: Any) -> dict[str, Any]:
    doc = json.loads(transfer.account_pick)
    assert isinstance(doc, dict)
    return doc


def test_pick_switches_when_base_full_and_other_has_room(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("private", 99.0)
    meter.set("work", 10.0)
    assert _start_pick(harness) == 0
    out = capsys.readouterr().out
    assert "account: private → work (source private full (" in out
    assert sorted(meter.fetched) == ["private", "work"]  # the ONE refresh
    transfer = _only_transfer()
    assert transfer.target_label == "work"
    assert transfer.target_config_dir == str(harness.work)
    pick = _pick_of(transfer)
    assert pick["base"] == "private" and pick["account"] == "work"
    assert pick["decision"] == "switch"


def test_pick_stays_when_both_full(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("private", 99.0)
    meter.set("work", 99.5)
    assert _start_pick(harness) == 0
    assert "account: private → private (source private full; no alternative" in (
        capsys.readouterr().out
    )
    transfer = _only_transfer()
    assert transfer.target_label == "private"
    pick = _pick_of(transfer)
    assert pick["decision"] == "stay" and pick["full"] is True


def test_pick_stays_when_unknown(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("work", 10.0)  # private has no reading at all
    assert _start_pick(harness) == 0
    assert "account: private → private (source private evidence stale or missing)" in (
        capsys.readouterr().out
    )
    transfer = _only_transfer()
    assert transfer.target_label == "private"
    assert _pick_of(transfer)["decision"] == "stay"


def test_pick_fails_open_on_an_invalid_config(
    harness: _Harness,
    meter: _Meter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from command_center import quota  # pylint: disable=import-outside-toplevel

    def _broken(*_a: Any, **_k: Any) -> Any:
        raise quota.PickError("relay_switch_weekly_pct invalid")

    monkeypatch.setattr(quota, "pick_account", _broken)
    meter.set("private", 99.0)
    meter.set("work", 10.0)
    assert _start_pick(harness) == 0
    assert "account: private → private (no pick (relay_switch_weekly_pct invalid)" in (
        capsys.readouterr().out
    )
    assert _only_transfer().target_label == "private"


def test_pick_refuses_an_unknown_base(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["continue-session", "start", "-A", "nope", "-P", "-f", str(harness.file)]
    assert cli.main(argv) == 1
    assert "-P: unknown Claude account 'nope'" in capsys.readouterr().err
    assert not meter.fetched and harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_pick_reused_on_retry(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("private", 99.0)
    meter.set("work", 10.0)
    harness.accept_on_sleep = False
    assert _start_pick(harness, "-w", "0") == continue_session.EXIT_WAITING
    first = _only_transfer()
    assert first.target_label == "work" and first.state == "opened"
    capsys.readouterr()
    meter.fetched.clear()
    meter.set("private", 10.0)  # a re-decision now would stay on private
    harness.accept_on_sleep = True
    assert _start_pick(harness) == 0
    out = capsys.readouterr().out
    assert "account: private → work (" in out and "[stored pick reused]" in out
    assert not meter.fetched  # never re-decided, no second refresh
    transfer = _only_transfer()
    assert transfer.transfer_id == first.transfer_id
    assert transfer.target_label == "work" and transfer.state == "finalized"
    assert transfer.account_pick == first.account_pick


def test_pick_disabled_seat_stored_pick_is_re_decided(
    harness: _Harness,
    meter: _Meter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2558: a stored pick naming a now-disabled account is never reused."""
    from command_center import config  # pylint: disable=import-outside-toplevel

    meter.set("private", 99.0)
    meter.set("work", 10.0)
    harness.accept_on_sleep = False
    assert _start_pick(harness, "-w", "0") == continue_session.EXIT_WAITING
    assert _only_transfer().target_label == "work"
    capsys.readouterr()
    meter.fetched.clear()
    monkeypatch.setattr(config, "claude_disabled_accounts", lambda: {"work"})
    # The already-opened successor keeps its account; the pick itself is re-decided.
    assert _start_pick(harness, "-w", "0") == continue_session.EXIT_WAITING
    out = capsys.readouterr().out
    assert "account: private → private (" in out
    assert "[stored pick reused]" not in out
    assert sorted(meter.fetched) == ["private", "work"]  # re-decided: one refresh


def test_pick_disabled_seat_error_fallback_names_enabled_label(
    harness: _Harness,
    meter: _Meter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2558: the fail-open fallback never stays on a disabled base."""
    from command_center import config, quota  # pylint: disable=import-outside-toplevel

    def _broken(*_a: Any, **_k: Any) -> Any:
        raise quota.PickError("relay_switch_weekly_pct invalid")

    monkeypatch.setattr(quota, "pick_account", _broken)
    monkeypatch.setattr(config, "claude_disabled_accounts", lambda: {"private"})
    meter.set("private", 10.0)
    meter.set("work", 10.0)
    assert _start_pick(harness) == 0
    out = capsys.readouterr().out
    assert "account: private → work (no pick (relay_switch_weekly_pct invalid)" in out
    assert "first enabled work" in out
    transfer = _only_transfer()
    assert transfer.target_label == "work"
    assert _pick_of(transfer)["decision"] == "switch"


def test_without_pick_account_is_explicit(
    harness: _Harness, meter: _Meter, capsys: pytest.CaptureFixture[str]
) -> None:
    meter.set("private", 99.0)
    meter.set("work", 10.0)
    assert harness.start() == 0
    assert "account: " not in capsys.readouterr().out
    assert not meter.fetched
    transfer = _only_transfer()
    assert transfer.target_label == "private" and transfer.account_pick == ""


# ------------------------------------- the own-session ``tp wake-wait`` doorbell (tp#2557)


def _wake_wait_transcript(tmp_path: Path, session_id: str) -> Path:
    """A transcript whose only pending work is a backgrounded ``tp wake-wait -S <id>``."""
    command = f"tp wake-wait -S {session_id} -t 3600 -j"
    use = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "u-ww1",
                    "name": "Bash",
                    "input": {"command": command, "run_in_background": True},
                }
            ],
        },
    }
    result = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "u-ww1", "content": "…"}],
        },
        "toolUseResult": {"stdout": "", "stderr": "", "backgroundTaskId": "ww1"},
    }
    path = tmp_path / "ww.jsonl"
    path.write_text(json.dumps(use) + "\n" + json.dumps(result) + "\n", encoding="utf-8")
    return path


def test_wake_wait_own_waiter_does_not_block_start_drain(
    harness: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(adapter, _Adapter)
    adapter.transcript = _wake_wait_transcript(tmp_path, SID)
    with Store() as store:
        src = continue_session.resolve_source(adapter, store, SID)
        assert src is not None
        inv = continue_session.peek_inventory(adapter, store, src)
    assert inv.clear
    assert [(item.kind, item.id) for item in inv.items] == [(inflight.KIND_KEEPWARM, "ww1")]
    assert harness.start("-D", "0") == 0
    assert "work is still in flight" not in capsys.readouterr().err


def test_wake_wait_other_sessions_waiter_still_refuses_start(
    harness: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    adapter = continue_session._adapter()  # noqa: SLF001
    assert isinstance(adapter, _Adapter)
    adapter.transcript = _wake_wait_transcript(tmp_path, "some-other-session")
    assert harness.start("-D", "0") == 1
    assert "work is still in flight" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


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
    """The source exited (the registry is empty) and no target transcript exists yet."""
    monkeypatch.setattr(harness.adapter, "discover", list)
    harness.adapter.transcript = harness.tmp / "no-such-transcript.jsonl"


def _launch_cmd(transfer_id: str, *extra: str) -> int:
    return cli.main(["continue-session", "launch", transfer_id, *extra])


def test_deferred_start_stores_without_launching(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _defer(harness, capsys)
    assert harness.launches == [] and doc["state"] == "deferred" and not doc["reused"]
    assert doc["prep_key"] == KEY and doc["park_generation"] == "gen-1"
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        assert transfer.transfer_id == doc["transfer"] and transfer.state == "deferred"
        assert store.get(transfer.target_session) is None  # no draft: nothing can launch it
        assert store.active_transfer(SID) is None
    stored = Path(doc["handoff_path"]).read_text(encoding="utf-8")
    prompt = Path(doc["prompt_path"]).read_text(encoding="utf-8")
    assert prompt.startswith(continue_session.HANDOFF_PROMPT_HEAD) and prompt.endswith(stored)
    assert f"transfer {doc['transfer']}" in prompt
    for path in (doc["handoff_path"], doc["prompt_path"]):
        assert oct(Path(path).stat().st_mode & 0o777) == "0o600"


def test_deferred_start_is_idempotent_by_key(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _defer(harness, capsys)
    again = _defer(harness, capsys)
    assert again["reused"] and again["transfer"] == first["transfer"]
    assert again["target_session"] == first["target_session"]
    with Store() as store:
        assert len(store.transfers_of(SID)) == 1


def test_deferred_crash_after_the_store_commit_returns_the_same_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller dies between the store commit and recording the result: its retry with
    the same key gets the same transfer id and target, even once the source is gone."""

    def _crash(*_a: Any, **_k: Any) -> int:
        raise KeyboardInterrupt

    real = continue_session._say_deferred  # pylint: disable=protected-access
    monkeypatch.setattr(continue_session, "_say_deferred", _crash)
    with pytest.raises(KeyboardInterrupt):
        harness.start("-L", "-K", KEY)
    with Store() as store:
        (stored,) = store.transfers_of(SID)
    monkeypatch.setattr(continue_session, "_say_deferred", real)
    _source_gone(harness, monkeypatch)
    doc = _defer(harness, capsys)
    assert doc["reused"] and doc["transfer"] == stored.transfer_id
    assert doc["target_session"] == stored.target_session


def test_deferred_key_of_another_source_is_refused(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    with Store() as store:
        store.ensure("other", cwd="/repo")
    _defer(harness, capsys)
    assert (
        cli.main(
            ["continue-session", "start", "-A", "private", "-f", str(harness.file)]
            + ["-L", "-K", KEY, "-s", "other", "-F"]
        )
        == 1
    )
    assert "belongs to transfer" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["-K", "k"], ["-L"], ["-L", "-K", " "], ["-L", "-K", "k", "-P"]])
def test_deferred_flags_that_do_not_combine(
    harness: _Harness, flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start(*flags) == 2
    assert "-L/--later" in capsys.readouterr().err
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_ordinary_start_refuses_a_deferred_transfer(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _defer(harness, capsys)
    assert harness.start() == 1
    err = capsys.readouterr().err
    assert f"transfer {doc['transfer']}" in err and "deferred" in err
    assert harness.launches == []
    assert harness.start("-L", "-K", "gen-2:" + SID) == 1  # another key: exclusive too
    with Store() as store:
        assert len(store.transfers_of(SID)) == 1


def test_deferred_abort_cancels_and_frees_the_source(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _defer(harness, capsys)
    assert cli.main(["continue-session", "abort", doc["transfer"], "-j"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "failed" and out["was"] == "deferred" and out["changed"]
    assert _launch_cmd(doc["transfer"]) == 1  # an aborted transfer never launches
    assert harness.launches == []
    capsys.readouterr()
    assert harness.start("-L", "-K", KEY, "-j") == 1  # the same key reports the failed one…
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    assert harness.start("-L", "-K", "gen-2:" + SID) == 0  # …and the source is free again


def test_launch_before_authorization_is_refused(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _defer(harness, capsys)
    _source_gone(harness, monkeypatch)
    assert _launch_cmd(doc["transfer"], "-j") == 1
    out = json.loads(capsys.readouterr().out)
    assert "not authorized" in out["message"] and out["state"] == "deferred"
    assert harness.launches == []


def test_launch_with_a_dead_source_opens_the_fixed_target_and_finalizes(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    assert _launch_cmd(doc["transfer"], "-n") == 0  # a dry run launches nothing
    assert harness.launches == []
    assert _launch_cmd(doc["transfer"]) == 0
    assert "deferred launch" in capsys.readouterr().out
    assert harness.launches == [doc["target_session"]]
    prompt = Path(doc["prompt_path"]).read_text(encoding="utf-8")
    with Store() as store:
        transfer = store.get_transfer(doc["transfer"])
        assert transfer is not None and transfer.state == "finalized"
        assert transfer.launch_at > 0 and transfer.target_session == doc["target_session"]
        job = store.get(doc["target_session"])
        assert job is not None and job.handed_off_from == SID
        assert (job.prompt or "").strip() == prompt.strip()
        source = store.get(SID)
        assert source is not None and source.handed_off_to == doc["target_session"]
        assert not source.close_requested_at  # no close armed on an exited source
    assert _launch_cmd(doc["transfer"]) == 0  # a retry of a finalized launch is a no-op
    assert harness.launches == [doc["target_session"]]


def test_launch_refuses_route_drift(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import config  # pylint: disable=import-outside-toplevel

    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    moved = {"private": harness.tmp / "elsewhere", "work": harness.work}
    monkeypatch.setattr(config, "claude_config_dirs", lambda: moved)
    assert _launch_cmd(doc["transfer"]) == 1
    assert "route drift" in capsys.readouterr().err
    shared = {"private": harness.private, "work": harness.work, "alias": harness.private}
    monkeypatch.setattr(config, "claude_config_dirs", lambda: shared)
    assert _launch_cmd(doc["transfer"]) == 1
    assert "unique label" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        transfer = store.get_transfer(doc["transfer"])
        assert transfer is not None and transfer.state == "authorized"


def test_launch_refuses_a_live_source_and_a_target_collision(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    assert _launch_cmd(doc["transfer"]) == 1  # the source is still in the registry
    assert "is live" in capsys.readouterr().err
    monkeypatch.setattr(harness.adapter, "discover", list)  # gone, but a transcript exists
    assert _launch_cmd(doc["transfer"]) == 1
    assert "collision" in capsys.readouterr().err
    assert harness.launches == []


def test_launch_never_relaunches_a_dead_successor(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    harness.accept_on_sleep = False
    monkeypatch.setattr(
        continue_session,
        "successor_state",
        lambda *_a, **_k: continue_session.DEAD_PREFIX + "process-gone",
    )
    assert _launch_cmd(doc["transfer"]) == 1
    assert "never relaunched" in capsys.readouterr().err
    assert harness.launches == [doc["target_session"]]
    with Store() as store:
        assert len(store.transfers_of(SID)) == 1  # no second transfer, no new target


def test_successor_grace_starts_at_the_launch_not_at_creation(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """A deferred transfer created hours before a delayed login is ``starting`` right
    after its launch, never ``dead:never-started`` timed from ``created_at``."""
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    with Store() as store:
        store.conn.execute(
            "UPDATE transfers SET created_at = 1 WHERE transfer_id = ?", (doc["transfer"],)
        )
        store.conn.commit()
        now = 50_000_000
        assert store.transition_transfer(doc["transfer"], "prepared", now)
        transfer = store.get_transfer(doc["transfer"])
        verdict = continue_session.successor_state(store, harness.adapter, transfer, now + 1000)
        assert verdict == continue_session.STARTING
        late = now + continue_session.LAUNCH_GRACE_S * 1000
        assert continue_session.successor_state(store, harness.adapter, transfer, late).startswith(
            continue_session.DEAD_PREFIX
        )


def test_deferred_salvage_needs_no_live_or_idle_source(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-L -F`` from another shell: a facts-only payload for a source that is gone."""
    monkeypatch.setattr(harness.adapter, "discover", list)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-park")
    with Store() as store:  # the store row still names the source's account
        store.update_fields(SID, config_dir=str(harness.work))
    argv = ["continue-session", "start", "-A", "private", "-F", "-L", "-K", KEY, "-s", SID, "-j"]
    assert cli.main(argv) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["state"] == "deferred" and harness.launches == []
    prompt = Path(doc["prompt_path"]).read_text(encoding="utf-8")
    assert prompt.startswith(continue_session.DEGRADED_NOTE)  # tp#3247 B5c: first instruction


def test_deferred_source_gone_stores_a_handoff_for_an_exited_source(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#3247 B5c: ``-L -G -f`` (reboot-resume's legacy path) — the handoff of a source
    that is gone, stored deferred; its prompt is no degraded salvage."""
    monkeypatch.setattr(harness.adapter, "discover", list)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-resume")
    with Store() as store:
        store.update_fields(SID, config_dir=str(harness.work))
    capsys.readouterr()
    assert harness.start("-L", "-G", "-K", KEY, "-s", SID, "-j") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["state"] == "deferred" and harness.launches == []
    prompt = Path(doc["prompt_path"]).read_text(encoding="utf-8")
    assert not prompt.startswith(continue_session.DEGRADED_NOTE)
    assert prompt.endswith(Path(doc["handoff_path"]).read_text(encoding="utf-8"))


def test_deferred_source_gone_refuses_a_live_source(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert harness.start("-L", "-G", "-K", KEY, "-s", SID, "-j") == 1
    with Store() as store:
        assert store.transfers_of(SID) == []


@pytest.mark.parametrize(
    "extra",
    [("-G",), ("-L", "-K", KEY, "-G", "-X", "-s", SID), ("-L", "-K", KEY, "-G", "-F")],
)
def test_source_gone_usage(
    harness: _Harness, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...]
) -> None:
    argv = ["continue-session", "start", "-A", "private", *extra]
    if "-F" not in extra:
        argv += ["-f", str(harness.file)]
    assert cli.main(argv) == 2
    assert "-G/--source-gone" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# tp#3247 B5i: an abort releases tp's reboot reservation
# --------------------------------------------------------------------------- #
B5I_SRC = "11111111-0000-4000-8000-0000000000b5"
B5I_TGT = "22222222-0000-4000-8000-0000000000b5"


def _b5i_reserved(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """A deferred transfer of the park whose reboot reservation tp confirmed."""
    from datetime import UTC, datetime

    from tpfake import FakeTp

    from command_center import reboot_reservations
    from command_center.transfer_store import DEFERRED, Transfer

    tp = FakeTp(now=lambda: datetime.now(UTC))
    monkeypatch.setattr(reboot_reservations, "spawn_tp", tp.run)
    tid = "tb5i00000001"
    with Store() as store:
        store.create_transfer(
            Transfer(
                transfer_id=tid,
                source_session=B5I_SRC,
                target_session=B5I_TGT,
                prompt_sha256="ab" * 32,
                prep_key=f"gen-b5i:{B5I_SRC}",
                park_generation="gen-b5i",
            ),
            1,
            state=DEFERRED,
        )
    got = reboot_reservations.Reservations().reserve(
        transfer=tid, source=B5I_SRC, target=B5I_TGT, generation="gen-b5i", role="clean"
    )
    assert got.ok and tp.slots[B5I_SRC]["transfer"] == tid
    return tp, tid


def _b5i_abort(capsys: pytest.CaptureFixture[str], tid: str) -> tuple[int, dict[str, Any]]:
    code = continue_session.cmd_abort(argparse.Namespace(transfer=tid, reason="test", json=True))
    return code, json.loads(capsys.readouterr().out)


def _b5i_intent(tid: str) -> Any:
    with Store() as store:
        return store.reboot_reservation(tid)


def test_manual_abort_releases_the_reboot_reservation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tp, tid = _b5i_reserved(monkeypatch)
    code, doc = _b5i_abort(capsys, tid)
    assert code == 0 and doc["state"] == "failed"
    assert doc["reservation_cleanup"] == "tp reboot reservation released"
    assert not tp.slots and _b5i_intent(tid).release_state == "released"
    assert tp.releases() == [["handoff", "-S", B5I_SRC, "-t", B5I_TGT, "-R", tid, "-x", "-j"]]


def test_daemon_sweep_abort_enqueues_the_release(monkeypatch: pytest.MonkeyPatch) -> None:
    tp, tid = _b5i_reserved(monkeypatch)
    with Store() as store:  # the sweep's core: no tp call of its own
        code, _message = continue_session.abort_transfer(store, tid, "dead successor", 5)
    assert code == 0 and tp.releases() == []
    intent = _b5i_intent(tid)
    assert intent.release_state == "pending" and intent.next_attempt == 0


def test_repeated_abort_reports_the_pending_cleanup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tp, tid = _b5i_reserved(monkeypatch)
    tp.fail = 1
    _b5i_abort(capsys, tid)
    code, doc = _b5i_abort(capsys, tid)
    assert code == 0 and doc["changed"] is False
    assert doc["reservation_cleanup"].startswith("tp reboot reservation release pending (attempt 1")
    assert len(tp.releases()) == 1  # a repeated abort only reports
    assert B5I_SRC in tp.slots


def test_lost_abort_cas_keeps_the_protection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tp, tid = _b5i_reserved(monkeypatch)
    real = Store.transition_transfer

    def moved_first(self: Store, transfer_id: str, to_state: str, now: int, **kw: Any) -> bool:
        self.conn.execute(  # the successor's accept won the race
            "UPDATE transfers SET state = 'accepted' WHERE transfer_id = ?", (transfer_id,)
        )
        self.conn.commit()
        return real(self, transfer_id, to_state, now, **kw)

    monkeypatch.setattr(Store, "transition_transfer", moved_first)
    code, doc = _b5i_abort(capsys, tid)
    assert code == 1 and doc["state"] == "accepted"
    assert doc["reservation_cleanup"] == ""
    assert _b5i_intent(tid).release_state == "" and tp.releases() == []
    assert tp.slots[B5I_SRC]["transfer"] == tid


def test_tp_failure_after_the_local_abort_committed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tp, tid = _b5i_reserved(monkeypatch)
    tp.down = True
    code, doc = _b5i_abort(capsys, tid)
    assert code == 0 and doc["changed"] is True and doc["state"] == "failed"
    assert "release pending" in doc["reservation_cleanup"]
    with Store() as store:
        assert store.get_transfer(tid).state == "failed"  # type: ignore[union-attr]
    intent = _b5i_intent(tid)
    assert intent.release_state == "pending" and intent.attempts == 1
    assert intent.next_attempt > 0


def _salvage_prompt(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
) -> dict[str, Any]:
    monkeypatch.setattr(harness.adapter, "discover", list)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-park")
    with Store() as store:
        store.update_fields(SID, config_dir=str(harness.work))
    capsys.readouterr()
    argv = ["continue-session", "start", "-A", "private", "-F", "-L", "-K", KEY, "-s", SID, "-j"]
    assert cli.main([*argv, *extra]) == 0
    return dict(json.loads(capsys.readouterr().out))


def test_salvage_note_says_handoff_written_when_the_original_validated(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _salvage_prompt(harness, capsys, monkeypatch, "-H")
    prompt = Path(doc["prompt_path"]).read_text(encoding="utf-8")
    head = prompt.split("\n\n", 1)[0]
    assert prompt.startswith(continue_session.degraded_note(True))
    assert continue_session.DEGRADED_WRITTEN in head
    assert continue_session.DEGRADED_NONE not in head
    assert "facts only" in head


def test_salvage_note_says_no_valid_handoff_otherwise(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _salvage_prompt(harness, capsys, monkeypatch)
    head = Path(doc["prompt_path"]).read_text(encoding="utf-8").split("\n\n", 1)[0]
    assert continue_session.DEGRADED_NONE in head
    assert continue_session.DEGRADED_WRITTEN not in head


def test_salvage_note_follows_the_persisted_fact_not_a_replaced_handoff(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handoff file replaced after preparation changes nothing: the fact persisted on
    the transfer decides, and the successor is never pointed at the handoff path."""
    doc = _salvage_prompt(harness, capsys, monkeypatch, "-H")
    prompt_file = Path(doc["prompt_path"])
    before = prompt_file.read_text(encoding="utf-8")
    Path(doc["handoff_path"]).write_text("# a handoff written later\n", encoding="utf-8")
    with Store() as store:
        transfer = store.get_transfer(doc["transfer"])
    assert transfer is not None
    assert continue_session.persisted_degraded_note(transfer) == continue_session.degraded_note(
        True
    )
    assert prompt_file.read_text(encoding="utf-8") == before
    assert doc["handoff_path"] not in before.split("\n\n", 1)[0]


# ------------------------- tp#3247 B11b: an iTerm-only tab that provably opened nothing


def _iterm_script(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, steps: list[Any]
) -> list[str]:
    """``_launch_iterm_only`` taking *steps* in turn: a launcher string, or a callable run
    with the target first (a racing ``start-job``) whose result is the launcher."""
    targets: list[str] = []

    def _open(target: str, *, timeout: float) -> str:
        del timeout
        targets.append(target)
        harness.launches.append(target)
        step = steps.pop(0)
        return str(step(target)) if callable(step) else str(step)

    monkeypatch.setattr(continue_session, "_launch_iterm_only", _open)
    return targets


def _b11b_authorized(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    return doc


def _b11b_state(transfer_id: str) -> Any:
    with Store() as store:
        transfer = store.get_transfer(transfer_id)
    assert transfer is not None
    return transfer


def test_b11b_tab_that_opened_nothing_is_authorized_again_and_relaunched(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient tab failure: the same transfer and fixed target go back to
    ``authorized`` (no ``failed``, reservations kept) and the next ``launch -I`` opens
    exactly one successor."""
    from command_center.transfer_store import REAUTHORIZED_NOTE  # pylint: disable=C0415

    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    claims: list[bool] = []

    def _tab_claims(sid: str) -> str:  # attempt 2's tab: its start-job claims the draft
        with Store() as store:
            claims.append(store.claim_draft(sid))
        return "iterm_api"

    opened = _iterm_script(harness, monkeypatch, ["", _tab_claims])
    assert _launch_cmd(tid, "-I") == 1
    assert "authorized again" in capsys.readouterr().err
    first = _b11b_state(tid)
    assert first.state == "authorized" and first.failure == REAUTHORIZED_NOTE
    assert first.target_session == target and first.launch_at > 0
    assert _archived(target)  # withdrawn: attempt 1's late start-job finds nothing
    with Store() as store:
        assert not store.claim_draft(target)
    assert _launch_cmd(tid, "-I") == 0
    assert opened == [target, target]  # the same fixed target both times
    done = _b11b_state(tid)
    assert done.state == "finalized" and done.launcher == "iterm_api"
    with Store() as store:
        assert [t.transfer_id for t in store.transfers_of(SID)] == [tid]  # one transfer
        assert not store.claim_draft(target)  # its one claim is taken: one successor
    assert claims == [True]


def test_b11b_uncertain_launch_is_not_reauthorized(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The withdraw lost (the tab's start-job claimed after all): launched, never put back
    to ``authorized`` and never retried; the existing reconcile owns it."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    harness.accept_on_sleep = False
    _iterm_script(harness, monkeypatch, [""])
    withdrawn = _claim_inside_withdraw(monkeypatch)
    assert _launch_cmd(doc["transfer"], "-I", "-w", "0") == continue_session.EXIT_WAITING
    assert withdrawn == [False]
    got = _b11b_state(doc["transfer"])
    assert got.state == "opened" and got.launcher == "unconfirmed" and not got.failure


def test_b11b_ordinary_launch_without_iterm_only_still_fails(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    harness.launcher = ""
    assert _launch_cmd(doc["transfer"]) == 1
    got = _b11b_state(doc["transfer"])
    assert got.state == "failed" and got.failure == "launch: no terminal tab"


def test_b11b_late_start_job_of_attempt_one_opens_no_second_successor(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 2 re-created the draft; attempt 1's late ``start-job`` claims it first, so
    attempt 2's own tab finds no draft: one successor, the one claim decides."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    claims: list[bool] = []

    def _late_then_own(sid: str) -> str:
        with Store() as store:
            claims.append(store.claim_draft(sid))  # attempt 1's late start-job
            claims.append(store.claim_draft(sid))  # attempt 2's own tab's start-job
        return "iterm_api"

    _iterm_script(harness, monkeypatch, ["", _late_then_own])
    assert _launch_cmd(tid, "-I") == 1
    assert _launch_cmd(tid, "-I") == 0
    assert claims == [True, False]
    assert _b11b_state(tid).state == "finalized"
    with Store() as store:
        job = store.get(target)
        assert job is not None and not job.draft and not job.archived


def test_b11b_claim_before_the_reopen_skips_the_second_tab(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 1's late ``start-job`` claims the restored draft before attempt 2 opens:
    attempt 2 opens no tab at all."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    opened = _iterm_script(harness, monkeypatch, [""])
    assert _launch_cmd(tid, "-I") == 1
    real = continue_session._create_successor  # pylint: disable=protected-access

    def _create_then_late_claim(store: Store, transfer: Any, *a: Any, **k: Any) -> None:
        real(store, transfer, *a, **k)
        assert store.claim_draft(transfer.target_session)  # attempt 1's tab, late

    monkeypatch.setattr(continue_session, "_create_successor", _create_then_late_claim)
    harness.accept_on_sleep = False
    assert _launch_cmd(tid, "-I", "-w", "0") == continue_session.EXIT_WAITING
    assert opened == [target]  # attempt 2 opened nothing: the draft was already claimed


def test_b11b_reauthorize_needs_a_withdrawn_unclaimed_draft(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.transfer_store import AUTHORIZED, PREPARED  # pylint: disable=C0415

    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    with Store() as store:
        assert not store.reauthorize_unopened(tid, 9)  # authorized, never launched
        assert store.transition_transfer(tid, PREPARED, 10)
        assert not store.transition_transfer(tid, AUTHORIZED, 11)  # no generic edge
        store.create_draft(target, "/repo", "aim")
        assert not store.reauthorize_unopened(tid, 12)  # a live draft can still be claimed
        assert store.claim_draft(target)
        assert not store.withdraw_draft(target)
        assert not store.reauthorize_unopened(tid, 13)  # claimed: the successor started
        assert store.get_transfer(tid).state == PREPARED  # type: ignore[union-attr]


# ------------------------------------------- start -T: the successor in this terminal


class _FakeChild:
    """A ``ccc start-job`` child that never runs anything (``wait`` returns at once); it
    counts as running (``poll`` → ``None``) until a test sets ``exited``."""

    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.waited = 0
        self.exited = False

    def poll(self) -> int | None:
        return 0 if self.exited else None

    def wait(self) -> int:
        self.waited += 1
        return 0


def _here(harness: _Harness, monkeypatch: pytest.MonkeyPatch, *, tty: bool = True) -> list[Any]:
    """``start -T`` seams: the terminal check, the child spawn (recorded as a launch) and the
    fd/signal switch (a no-op here; ``tests/test_foreground.py`` covers it for real)."""
    from command_center import foreground  # pylint: disable=import-outside-toplevel

    children: list[Any] = []

    def _popen(argv: list[str]) -> _FakeChild:
        harness.launches.append(argv[-1])
        children.append(_FakeChild(argv))
        return children[-1]

    monkeypatch.setattr(continue_session, "terminal_ok", lambda: tty)
    monkeypatch.setattr(foreground, "_popen", _popen)
    monkeypatch.setattr(foreground.ForegroundChild, "_quiet", lambda self: None)
    monkeypatch.setattr(foreground.ForegroundChild, "_restore", lambda self: None)
    monkeypatch.setattr(
        continue_session,
        "_launch",
        lambda *_a, **_k: pytest.fail("the tab ladder must not run under -T"),
    )
    return children


def test_this_terminal_runs_the_successor_as_a_child_and_finalizes(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    children = _here(harness, monkeypatch)
    assert harness.start("-T") == 0
    (transfer,) = _transfers()
    assert len(children) == 1
    child = children[0]
    assert child.argv == ["ccc", "start-job", "--no-grant", transfer.target_session]
    assert child.waited == 1  # start returns only once the session has exited
    assert transfer.state == "finalized" and transfer.launcher == "this_terminal"
    assert "(this_terminal); waiting for it to accept" in capsys.readouterr().out


def test_this_terminal_refuses_without_a_terminal_and_writes_nothing(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    children = _here(harness, monkeypatch, tty=False)
    assert harness.start("-T") == 2
    assert not children and not _transfers()
    assert "needs a terminal on stdin and stdout" in capsys.readouterr().err


def test_this_terminal_excludes_later(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _here(harness, monkeypatch)
    assert harness.start("-T", "-L", "-K", "g:x") == 2
    assert _transfers() == []
    assert "excludes -L/--later" in capsys.readouterr().err


def test_this_terminal_never_relaunches_a_dead_successor(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    children = _here(world.harness, monkeypatch)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=True)  # its first prompt, then it hangs: no-accept

    world.script = script
    assert world.harness.start("-T") == 1
    assert len(children) == 1 and children[0].waited == 1  # one child, still awaited
    assert [t.state for t in _transfers()] == ["failed"]
    assert "a successor in this terminal is never relaunched" in capsys.readouterr().err


def _on_sleep(harness: _Harness, monkeypatch: pytest.MonkeyPatch, after: float, act: Any) -> None:
    """Run *act* at every ``_sleep`` once the harness clock reached *after* seconds."""
    inner = continue_session._sleep  # pylint: disable=protected-access

    def _sleep(seconds: float) -> None:
        inner(seconds)
        if harness.clock >= after:
            act()

    monkeypatch.setattr(continue_session, "_sleep", _sleep)


def test_this_terminal_waits_past_the_deadline_while_the_child_runs(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-w 0`` would time out (exit 3) on the ladder; with ``-T`` the wait goes on while the
    child runs and the late accept finalizes (exit 0)."""
    from command_center.transfer_store import ACCEPTED  # pylint: disable=C0415

    children = _here(harness, monkeypatch)
    harness.accept_on_sleep = False

    def _accept() -> None:
        with Store() as store:
            active = store.active_transfer(SID)
            if active is not None:
                store.transition_transfer(active.transfer_id, ACCEPTED, 1)

    _on_sleep(harness, monkeypatch, 20.0, _accept)
    assert harness.start("-T", "-w", "0") == 0
    assert harness.clock >= 20.0
    (transfer,) = _transfers()
    assert transfer.state == "finalized"
    assert len(children) == 1 and children[0].waited == 1
    assert "still" not in capsys.readouterr().err


def test_this_terminal_child_exit_before_accept_fails_not_waits(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The child exits unaccepted: the transfer fails (exit 1, nothing moved), never the
    ``waiting`` exit 3 whose re-run would start a second successor."""
    children = _here(harness, monkeypatch)
    harness.accept_on_sleep = False

    def _exit() -> None:
        children[0].exited = True

    _on_sleep(harness, monkeypatch, 6.0, _exit)
    assert harness.start("-T", "-w", "600") == 1
    assert harness.clock < 600
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure == (f"aborted: successor dead: {continue_session.EXITED_HERE}")
    assert len(children) == 1 and children[0].waited == 1
    err = capsys.readouterr().err
    assert "a successor in this terminal is never relaunched" in err
    assert "Re-run" not in err


def test_this_terminal_claim_after_never_started_waits_past_the_deadline(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The draft is claimed between the ``never-started`` verdict and the withdraw: the
    re-wait under ``-T`` also ignores the ``-w`` deadline while the child runs, so the late
    accept finalizes (exit 0), never the ``waiting`` exit 3."""
    children = _here(world.harness, monkeypatch)
    claimed = _claim_after_never_started(world, monkeypatch)
    wait = continue_session.LAUNCH_GRACE_S + 5
    accept_at = wait + 60

    def script(w: _World) -> None:
        if claimed and w.harness.clock >= accept_at:
            w.accept()

    world.script = script
    assert world.harness.start("-T", "-w", str(wait)) == 0
    assert world.harness.clock >= accept_at
    assert claimed == ["dead:never-started"]
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and not transfer.failure
    assert len(children) == 1 and children[0].waited == 1
    err = capsys.readouterr().err
    assert continue_session.ABORT_STARTED_PREFIX in err and "still" not in err


def test_this_terminal_opener_refuses_a_second_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import foreground  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(foreground, "_popen", _FakeChild)
    monkeypatch.setattr(foreground.ForegroundChild, "_quiet", lambda self: None)
    monkeypatch.setattr(foreground.ForegroundChild, "_restore", lambda self: None)
    here = foreground.ForegroundChild()
    assert here.launch("a", timeout=1.0) == foreground.LAUNCHER_THIS_TERMINAL
    assert here.launch("b", timeout=1.0) == ""
    assert here.finish() == 0


def test_start_help_lists_this_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-T, --this-terminal" in out


# ------------------------------------------------- tp#3396 B4: no silent tmux landing

_REAL_LAUNCH = continue_session._launch  # pylint: disable=protected-access  # pre-harness


def _source_terminal(
    monkeypatch: pytest.MonkeyPatch, *, app: str = "ghostty", panes: frozenset[str] = frozenset()
) -> None:
    """The source PID (4242) on ``/dev/ttys004`` under *app*; *panes* = the tmux pane ttys."""
    from command_center import terminal  # pylint: disable=import-outside-toplevel
    from command_center.snapshot import PsRow  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(terminal, "ps_table", lambda: {4242: PsRow(1, "ttys004", "S", "claude")})
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", lambda *_a: app)
    monkeypatch.setattr(terminal, "tmux_pane_ttys", lambda: panes)


def _ghostty_relay(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``launcher = "ghostty"`` with the real ``_launch`` → ``start_job_launch`` ladder; the
    tmux windows it opens are recorded (none may open on a tab-only relay)."""
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    monkeypatch.setattr(terminal, "pinned_backend", terminal.Backend)  # osascript present
    monkeypatch.setattr(continue_session, "_launch", _REAL_LAUNCH)
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    tmux: list[str] = []

    def _tmux_window(command: str, cwd: str | None = None) -> Any:
        del cwd
        tmux.append(command)
        return terminal.TmuxLanding("ccc", "ccc:1", "%1")

    monkeypatch.setattr(terminal, "_tmux_window", _tmux_window)
    return tmux


def _recorded_launches(
    monkeypatch: pytest.MonkeyPatch, harness: _Harness, results: list[str]
) -> list[dict[str, Any]]:
    """``terminal.start_job_launch`` returning *results* in turn (the last repeats)."""
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    calls: list[dict[str, Any]] = []

    def _start_job_launch(session_id: str, **kwargs: Any) -> str:
        harness.launches.append(session_id)
        calls.append(kwargs)
        return results[min(len(calls), len(results)) - 1]

    monkeypatch.setattr(terminal, "start_job_launch", _start_job_launch)
    return calls


def test_launch_policy_comes_from_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    src = continue_session.Source(session_id=SID, pid=4242)
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        _source_terminal(monkeypatch)
        policy = continue_session.launch_policy(store, src)
        assert policy.tab_only and policy.backend == "ghostty" and "Ghostty" in policy.reason
        _source_terminal(monkeypatch, panes=frozenset({"/dev/ttys004"}))  # a tmux pane wins
        assert not continue_session.launch_policy(store, src).tab_only
        _source_terminal(monkeypatch, app="")  # no GUI app; an iTerm session id is proof
        assert not continue_session.launch_policy(store, src).tab_only
        store.update_fields(SID, iterm_session_id="w0t0p0:ABC")
        assert continue_session.launch_policy(store, src).tab_only
        _source_terminal(monkeypatch, app="", panes=None)  # type: ignore[arg-type]
        assert not continue_session.launch_policy(store, src).tab_only  # panes unknown
        assert not continue_session.launch_policy(
            store, continue_session.Source(session_id=SID)
        ).tab_only
        monkeypatch.setattr(terminal, "_configured_launcher", lambda: "tmux")
        _source_terminal(monkeypatch)
        assert continue_session.launch_policy(store, src) == continue_session.LaunchPolicy(
            "tmux", reason="launcher is tmux"
        )


def test_gui_source_refused_ghostty_fails_withdraws_and_never_tmux(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    denied = "execution error: Not authorized to send Apple events to Ghostty. (-1743)"
    monkeypatch.setattr(
        terminal,
        "_ghostty",
        lambda *_a, **_k: terminal.TabResult(terminal.TAB_REFUSED, detail=denied),
    )
    harness.accept_on_sleep = False
    assert harness.start() == 1
    transfer = _only_transfer()
    assert transfer.state == "failed" and transfer.failure == "launch: no terminal tab"
    assert _archived(transfer.target_session)  # the draft is withdrawn
    assert not tmux
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("error: no Ghostty tab opened for successor")
    assert "launcher ghostty" in last and "-1743" in last and "Ghostty (/dev/ttys004)" in last
    assert "ccc config set launcher ghostty" in last and "ccc terminal-probe -j" in last


def test_outside_start_against_a_gui_source_is_tab_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    _source_terminal(monkeypatch)
    _ghostty_relay(monkeypatch)
    calls = _recorded_launches(monkeypatch, harness, ["ghostty"])
    assert cli.main(_outside("-s", SID)) == 0
    assert calls and all(c["tab_only"] and c["backend"] == "ghostty" for c in calls)


def test_missing_osascript_with_a_gui_source_is_a_refusal(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    monkeypatch.setattr(
        terminal,
        "pinned_backend",
        lambda name: terminal.Backend(name, available=False, reason=terminal.REASON_NO_OSASCRIPT),
    )
    harness.accept_on_sleep = False
    assert harness.start() == 1
    assert _only_transfer().state == "failed" and not tmux
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert "(launcher ghostty: no osascript)" in last


def test_the_relaunch_after_a_dead_first_launch_stays_tab_only(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    calls = _recorded_launches(
        monkeypatch, world.harness, ["ghostty", terminal.LaunchOutcome("", reason="x")]
    )
    assert world.harness.start() == 1  # first never starts; the relaunch opens no tab
    assert len(calls) == 2 and all(c["tab_only"] for c in calls)
    by_target = {t.target_session: t for t in _transfers()}
    first, second = (by_target[target] for target in world.harness.launches)
    assert first.failure == "aborted: successor dead: never-started"
    assert second.state == "failed" and not tmux


def test_an_uncertain_ghostty_launch_claimed_late_is_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    monkeypatch.delenv(continue_session.LATE_LAUNCH_ENV)  # the default grace
    monkeypatch.setattr(
        terminal,
        "_ghostty",
        lambda *_a, **_k: terminal.TabResult(terminal.TAB_UNCERTAIN, detail="timed out"),
    )
    targets: list[str] = []
    real = terminal.start_job_launch

    def _start_job_launch(session_id: str, **kwargs: Any) -> str:
        targets.append(session_id)
        world.harness.launches.append(session_id)
        return real(session_id, **kwargs)

    monkeypatch.setattr(terminal, "start_job_launch", _start_job_launch)

    def script(w: _World) -> None:
        active = w.active()
        if active is not None and active.target_launched_at == 0:
            w.claim()  # the tab existed after all: its start-job claims the draft
        elif active is not None and active.state == "opened":
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert len(targets) == 1 and not tmux
    assert "tab is unconfirmed" in capsys.readouterr().err


def test_a_tmux_pane_source_lands_in_tmux_and_announces_it_before_a_fast_accept(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    _source_terminal(monkeypatch, panes=frozenset({"/dev/ttys004"}))
    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    pushes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        continue_session, "_push_detached", lambda msg, cwd: pushes.append((msg, cwd))
    )

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        with Store() as store:  # the successor claims AND accepts before the opened: check
            assert store.claim_draft(target)
            active = store.active_transfer(SID)
            assert active is not None
            assert store.accept_transfer(active.transfer_id, 1) is not None
        return terminal.LaunchOutcome("tmux", tmux=terminal.TmuxLanding("ccc", "ccc:5", "%9"))

    monkeypatch.setattr(continue_session, "_launch", _launch)
    assert harness.start() == 0
    transfer = _only_transfer()
    out = capsys.readouterr().out
    line = (
        f"tmux: successor {transfer.target_session} runs in tmux ccc:5 — attach: "
        "tmux attach -t ccc:5"
    )
    assert line in out and "opened:" not in out
    assert pushes == [(line, transfer.cwd)]  # exactly once
    assert transfer.launcher == "tmux"


def test_a_tmux_landing_without_pane_details_gives_the_session_hint(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(terminal, "tmux_session_name", lambda: "work")
    pushes: list[str] = []
    monkeypatch.setattr(continue_session, "_push_detached", lambda msg, _cwd: pushes.append(msg))
    harness.launcher = "tmux"  # a plain string: no landing ids
    assert harness.start() == 0
    out = capsys.readouterr().out
    assert "runs in tmux session work (window unknown) — attach: tmux attach -t work" in out
    assert len(pushes) == 1


def test_a_failing_push_hook_never_delays_or_fails_the_relay(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess  # pylint: disable=import-outside-toplevel

    from command_center import codex_login  # pylint: disable=import-outside-toplevel

    hook = tmp_path / "push.sh"
    hook.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    hook.chmod(0o755)
    monkeypatch.setenv(codex_login.PUSH_HOOK_ENV, str(hook))
    spawned: list[dict[str, Any]] = []

    class _Child:  # never awaited: wait/communicate would fail the test
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            spawned.append({"argv": argv, **kwargs})
            self.stdin = self

        def write(self, _text: str) -> int:
            raise BrokenPipeError("the hook exited at once")

        def close(self) -> None:
            raise AssertionError("unreachable after the failed write")

        def wait(self, *_a: Any, **_k: Any) -> int:
            raise AssertionError("the push is never awaited")

        communicate = wait

    harness.launcher = "tmux"
    assert harness.start() == 0  # the real hook exits 3: the relay does not care
    with monkeypatch.context() as patch:  # the spawn itself: detached, never awaited
        patch.setattr(subprocess, "Popen", _Child)
        continue_session._push_detached("m", "/repo")  # pylint: disable=protected-access
    assert len(spawned) == 1 and spawned[0]["argv"] == [str(hook)]
    assert spawned[0]["start_new_session"] is True
    assert spawned[0]["stdout"] == spawned[0]["stderr"] == subprocess.DEVNULL

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("exec format error")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", _boom)
        continue_session._push_detached("m", "/repo")  # pylint: disable=protected-access
    monkeypatch.setenv(codex_login.PUSH_HOOK_ENV, "off")
    continue_session._push_detached("m", "/repo")  # pylint: disable=protected-access


def test_this_terminal_builds_no_launch_policy(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _here(harness, monkeypatch)
    _source_terminal(monkeypatch)
    monkeypatch.setattr(
        continue_session,
        "launch_policy",
        lambda *_a: pytest.fail("-T runs the successor here: no tab policy"),
    )
    assert harness.start("-T") == 0
    assert _only_transfer().launcher == "this_terminal"


# ------------------------------------------ the lineage relay burst guard (tp#3484)


def _seed_relay_burst(count: int) -> None:
    """*count* finalized relays ending in SID, one a minute: the lineage of a facts-only
    successor that re-ran its source's relay instruction six times."""
    from command_center.models import now_ms  # pylint: disable=import-outside-toplevel
    from command_center.transfer_store import Transfer, new_transfer_id  # pylint: disable=C0415

    now = now_ms()
    chain = [f"ancestor-{i}" for i in range(count)] + [SID]
    with Store() as store:
        for i, (source, target) in enumerate(zip(chain, chain[1:], strict=False)):
            at = now - (count - i) * 60_000
            row = store.create_transfer(
                Transfer(
                    transfer_id=new_transfer_id(), source_session=source, target_session=target
                ),
                at,
            )
            store.conn.execute(
                "UPDATE transfers SET state = 'finalized', accepted_at = ? WHERE transfer_id = ?",
                (at, row.transfer_id),
            )
        store.conn.commit()


def _relay_burst_log(kind: str) -> list[str]:
    from command_center import config  # pylint: disable=import-outside-toplevel

    path = config.app_home() / "events.log"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [line for line in lines if f"\thandoff\trelay burst {kind}" in line]


def _outgoing() -> list[Any]:
    with Store() as store:
        return [t for t in store.transfers_of(SID) if t.source_session == SID]


@pytest.mark.parametrize(("seeded", "refused"), [(3, True), (2, False)])
def test_relay_burst_refuses_the_next_relay_of_a_burst(
    harness: _Harness, capsys: pytest.CaptureFixture[str], seeded: int, refused: bool
) -> None:
    """A lineage with 3 relays in 30 min refuses the 4th start before any relay write
    (one events.log line, no transfer row, no launch); 2 relays pass."""
    _seed_relay_burst(seeded)
    capsys.readouterr()
    code = harness.start()
    err = capsys.readouterr().err
    if not refused:
        assert code == 0 and len(_outgoing()) == 1 and "relay burst" not in err
        return
    assert code == 1
    assert any(line.startswith("error: relay burst: session sess-000") for line in err.splitlines())
    assert "3rd relay of its lineage within 30 min" in err and "do NOT retry" in err
    assert not _outgoing() and not harness.launches
    (line,) = _relay_burst_log("refused")
    assert line.split("\t")[1] == SID and "3 relays in 30 min" in line


def test_relay_burst_usage_and_dry_run_write_nothing(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-B`` needs ``-X`` (exit 2, nothing written); ``-n`` refuses without a log line."""
    _seed_relay_burst(3)
    capsys.readouterr()
    assert harness.start("-B") == 2
    assert "-B/--allow-burst needs -X/--outside" in capsys.readouterr().err
    assert harness.start("-n") == 1
    assert "error: relay burst:" in capsys.readouterr().err
    assert not _outgoing() and not harness.launches
    assert not _relay_burst_log("")


def test_relay_burst_refuses_a_supersede_and_keeps_an_identical_retry(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A differing re-run whose active transfer's successor is dead is refused BEFORE the
    abort (the old transfer stays, no new row); the identical retry keeps its admission."""
    first = _first_opened(world)
    _seed_relay_burst(3)
    world.harness.clock += continue_session.LAUNCH_GRACE_S + 1  # never started: dead
    original = world.harness.file.read_text(encoding="utf-8")
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    capsys.readouterr()
    assert world.harness.start() == 1
    assert "error: relay burst:" in capsys.readouterr().err
    (kept,) = _outgoing()
    assert kept.transfer_id == first.transfer_id and kept.state == "opened"
    world.harness.file.write_text(original, encoding="utf-8")
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (driven,) = _outgoing()
    assert driven.transfer_id == first.transfer_id and driven.state == "finalized"
    assert len(_relay_burst_log("refused")) == 1


def test_relay_burst_operator_override_from_outside(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``start -X -s SID -B`` relays past the guard with a note and one override line;
    ``-n -X -B`` prints the note only."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    _seed_relay_burst(3)
    capsys.readouterr()
    assert cli.main(_outside("-s", SID, "-B", "-n")) == 0
    assert "note: relay burst override (-B): 3 relays in 30 min" in capsys.readouterr().err
    assert not _relay_burst_log("") and not _outgoing()
    assert cli.main(_outside("-s", SID, "-B")) == 0
    assert "note: relay burst override (-B):" in capsys.readouterr().err
    (transfer,) = _outgoing()
    assert harness.launches == [transfer.target_session]
    assert len(_relay_burst_log("override (-B)")) == 1 and not _relay_burst_log("refused")
