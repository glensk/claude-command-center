"""A cold session is never started by automation: ``ccc await``, attached prompts, the resume
after a usage limit, and the two ``fire-*`` commands each ask the gate script first.

The gate is a real script answering from a list of exit codes (the last one repeats); the
pasters, launchers and ``os.execvp`` are recording fakes, so nothing is typed or started.
"""

# pylint: disable=unbalanced-tuple-unpacking  # `[(x, _)] = …` asserts exactly one
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_await_delivery import (  # noqa: F401  # pylint: disable=unused-import  # registers the fixture
    NOW,
    SID,
    _claimable,
    _deliver,
    _fire_await,
    _fired,
    _live,
    _state,
    env_fixture,
)

from command_center import cli, cold_gate, config, daemon, resume, terminal, usage
from command_center.bridge_target import PasteResult
from command_center.models import LiveSession
from command_center.store import Store

pytestmark = pytest.mark.real_cold_gate

MISSING = -1
#: Every answer that is not "start": exit code (or no script) → the hold's code.
HOLDS = [(3, "cold"), (4, "offline"), (1, "no_gate"), (MISSING, "no_gate")]
holds = pytest.mark.parametrize(("code", "held"), HOLDS)

Gate = Callable[..., Path]

_SCRIPT = """#!/bin/sh
echo "$*" >> "$0.log"
read -r first rest < "$0.codes"
[ -n "$rest" ] && echo "$rest" > "$0.codes"
exit "$first"
"""


@pytest.fixture(name="gate")
def gate_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Gate:
    """``gate(3, 0)`` makes the script answer 3, then 0 for ever; returns its call log."""
    script = tmp_path / "gate"
    monkeypatch.setattr(cold_gate, "script_path", lambda: script)

    def answers(*codes: int) -> Path:
        script.unlink(missing_ok=True)
        if codes != (MISSING,):
            script.write_text(_SCRIPT)
            script.chmod(0o755)
            script.with_suffix(".codes").write_text(" ".join(map(str, codes)) + "\n")
        return script.with_suffix(".log")

    return answers


# --------------------------------------------------------------------------- the question
def test_default_script_is_missing_and_its_path_is_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An install without a gate script must hold and say which key to set; the configured
    script gets the session and its account."""
    assert cold_gate.script_path() == config.claude_home() / "hooks" / "cold-gate.py"
    answer = cold_gate.ask(SID)
    assert answer == (cold_gate.NO_ANSWER, "script not found")
    assert "cold_gate_script" in cold_gate.held_text(answer, SID)

    script = tmp_path / "own-gate"  # any executable, not only Python
    script.write_text(f'#!/bin/sh\n[ "$*" = "-q {SID} -c /acct" ] && exit 3\nexit 0\n')
    script.chmod(0o755)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(cold_gate_script=str(script)))
    assert cold_gate.ask(SID, "/acct").code == cold_gate.COLD
    assert cold_gate.ask(SID).start


def test_a_held_delivery_names_the_configured_start_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user sent to ``ccc resume`` although another command starts cold sessions."""
    cold = cold_gate.Answer(cold_gate.COLD)
    assert f"`ccc resume {SID}`" in cold_gate.held_text(cold, SID)
    monkeypatch.setattr(
        config, "load_config", lambda: config.Config(cold_gate_start_line="go on {session}")
    )
    assert cold_gate.held_text(cold, SID).endswith(f"`go on {SID}`")


def test_a_gate_that_hangs_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also: a ``.py`` script needs no execute bit."""
    script = tmp_path / "gate.py"
    script.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(cold_gate, "script_path", lambda: script)
    monkeypatch.setattr(cold_gate, "TIMEOUT_SEC", 0.2)
    assert cold_gate.ask(SID).code == cold_gate.NO_ANSWER


# --------------------------------------------------------------------------- ccc await
@holds
@pytest.mark.parametrize("closed", [False, True])
def test_await_holds_a_group_and_counts_no_attempt(
    env: dict[str, Any], gate: Gate, code: int, held: str, closed: bool
) -> None:
    gate(code)
    gid = _fired(env)
    live = [] if closed else [_live(env)]
    messages: list[str] = []
    for now in (NOW + 200, NOW + 9000):
        report, typed, launched, notes = _deliver(env, live=live, now=now)
        assert not typed and not launched and report.held == [f"{gid}:{held}"]
        messages += notes.messages
    group = env["store"].get_await_group(gid)
    assert (group.state, group.delivery_attempts) == ("fired", 0)
    assert len(messages) == (0 if held == "offline" else 1)
    if held == "cold":
        assert f"`ccc resume {SID}`" in messages[0]


def test_a_night_wake_waits_until_the_user_typed(env: dict[str, Any], gate: Gate) -> None:
    """Replay: a command source fired at night for an idle session whose last answer was
    hours old, and the event was typed into its tab. It must wait, however many passes run,
    and reach the session once, after its user made it warm again."""
    log = gate(3)
    gid = _fired(env)
    for minute in range(3):
        _report, typed, launched, _notes = _deliver(
            env, live=[_live(env)], now=NOW + 200 + 60 * minute
        )
        assert not typed and not launched
    assert log.read_text().splitlines() == [f"-q {SID} -c {env['acct']}"] * 3
    gate(0)
    report, typed, _launched, _notes = _deliver(env, live=[_live(env)], now=NOW + 9000)
    assert report.delivered == [gid] and len(typed) == 1
    _report, typed, _launched, _notes = _deliver(env, live=[_live(env)], now=NOW + 9060)
    assert not typed


def test_await_cold_between_the_first_answer_and_the_paste(env: dict[str, Any], gate: Gate) -> None:
    gate(0, 3)
    gid = _fired(env)
    report, typed, _launched, notes = _deliver(env, live=[_live(env)])
    group = env["store"].get_await_group(gid)
    assert not typed and report.held == [f"{gid}:cold"] and len(notes.messages) == 1
    assert (group.state, group.delivery_attempts) == ("fired", 0)


def test_await_partial_paste_is_not_repeated_by_a_cold_hold(
    env: dict[str, Any], gate: Gate
) -> None:
    """The text already sits in the box: the group blocks; a later pass holds nothing."""
    gate(0, 0, 3)
    gid = _fired(env)

    def paster(_live_session: LiveSession, _text: str, claim: Any) -> PasteResult:
        assert claim()
        return PasteResult(state="partial", tab="T")

    _deliver(env, live=[_live(env)], paster=paster)
    assert _state(env, gid) == "blocked"
    report, typed, _launched, _notes = _deliver(env, live=[_live(env)], now=NOW + 260)
    assert not typed and not report.held


def test_a_group_disarmed_while_held_or_during_the_pass_is_never_delivered(
    env: dict[str, Any], gate: Gate
) -> None:
    """The creator replaced its event: neither a held group nor one disarmed after the pass
    read it reaches the session."""
    store: Store = env["store"]
    gate(3)
    first = _fired(env)
    _deliver(env, live=[_live(env)])
    assert store.disarm_group(first, NOW + 210)
    gate(0)
    second = _fired(env)

    def paster(_live_session: LiveSession, _text: str, claim: Any) -> PasteResult:
        assert store.disarm_group(second, NOW + 220)
        assert not claim()
        return PasteResult(refusal="claim_lost")

    report, _typed, launched, _notes = _deliver(env, live=[_live(env)], paster=paster)
    assert not launched and not report.delivered
    assert [_state(env, gid) for gid in (first, second)] == ["disarmed", "disarmed"]


@holds
def test_fire_await_with_an_old_token_resumes_nothing(
    env: dict[str, Any], gate: Gate, monkeypatch: pytest.MonkeyPatch, code: int, held: str
) -> None:
    """The tab was opened while the session was warm and runs later."""
    del held
    gate(code)
    gid, token = _claimable(env)
    assert _fire_await(monkeypatch, env, gid, token) == (1, [])
    group = env["store"].get_await_group(gid)
    assert (group.state, group.delivery_attempts, group.delivery_token) == ("fired", 0, token)


# --------------------------------------------------------------------------- attached prompts
@pytest.fixture(name="att")
def att_fixture(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A session with a due attached prompt; new tabs, pastes and notices are recorded."""
    seen = SimpleNamespace(tabs=[], pasted=[], notes=[], fire_at=int(time.time()) - 10)
    monkeypatch.setattr(usage, "read_usage", lambda _label: None)
    monkeypatch.setattr(daemon, "notify", lambda _t, message, _c: seen.notes.append(message))
    monkeypatch.setattr(terminal, "fire_attached_in_new_tab", seen.tabs.append)
    with Store() as store:
        store.ensure(SID, cwd="/tmp")
        store.update_fields(SID, prompt="go on", fire_at=seen.fire_at)
    return seen


def _attached_pass(att: SimpleNamespace, live: bool) -> daemon.DaemonReport:
    def paster(_live_session: LiveSession, text: str, claim: Any) -> PasteResult:
        if not claim():
            return PasteResult(refusal="claim_lost")
        att.pasted.append(text)
        return PasteResult(state="sent")

    entry = LiveSession(pid=1, session_id=SID, cwd="/tmp", alive=True)
    report = daemon.DaemonReport()
    with Store() as store:
        daemon._deliver_attached_prompts(
            store, config.load_config(), report, False, {SID: entry} if live else {}, paster=paster
        )
    return report


def _fire_at() -> int:
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.prompt == "go on"
    return row.fire_at


@holds
@pytest.mark.parametrize("live", [True, False])
def test_attached_prompt_stays_as_it_is(
    att: SimpleNamespace, gate: Gate, code: int, held: str, live: bool
) -> None:
    gate(code)
    for _ in range(2):
        report = _attached_pass(att, live)
        assert report.attached_held == [f"{SID[:8]}:{held}"] and not report.reset_fired
    assert not att.tabs and not att.pasted and _fire_at() == att.fire_at
    assert len(att.notes) == (0 if held == "offline" else 1)
    gate(0)
    _attached_pass(att, live)
    assert (att.pasted, att.tabs) == ((["go on"], []) if live else ([], [SID]))


def test_attached_prompt_cold_right_before_the_paste(att: SimpleNamespace, gate: Gate) -> None:
    gate(0, 3)
    report = _attached_pass(att, live=True)
    assert report.attached_held == [f"{SID[:8]}:cold"] and not att.pasted
    assert _fire_at() == att.fire_at


@holds
def test_fire_attached_resumes_nothing(
    att: SimpleNamespace, gate: Gate, monkeypatch: pytest.MonkeyPatch, code: int, held: str
) -> None:
    del held
    gate(code)
    monkeypatch.setattr(os, "execvp", lambda *_a: pytest.fail("resumed"))
    assert cli.main(["fire-attached", SID]) == 1
    assert _fire_at() == att.fire_at


# --------------------------------------------------------------------------- the usage limit
@holds
def test_limit_resume_leaves_the_halted_session_alone(
    tmp_path: Path, gate: Gate, monkeypatch: pytest.MonkeyPatch, code: int, held: str
) -> None:
    """Neither the reap (it closes the tab) nor the resume runs; no attempt counts, and the
    notice is not repeated by a watcher that starts with the saved queue."""
    done: list[str] = []
    notes: list[str] = []
    monkeypatch.setattr(resume, "_reap_fresh", lambda *_a: done.append("reap"))

    def launch(*_a: object, **_k: object) -> bool:
        done.append("launch")
        return True

    monkeypatch.setattr(resume, "_launch_resume", launch)
    monkeypatch.setattr(resume, "notify", lambda _t, message, _c: notes.append(message))
    monkeypatch.setattr(resume, "is_resumable", lambda *_a: True)
    cfg = config.Config(resume_halted=True)
    now = resume.now_ms()
    seen = {SID: resume.Observation(True, "idle", True, 100, str(tmp_path), "r")}
    state = resume.QueueState(
        reset_confirmed_at={"": now}, entries={SID: resume.Entry(SID, "r", str(tmp_path))}
    )
    adapter: Any = SimpleNamespace()

    def turn(state: resume.QueueState, at: int) -> resume.QueueState:
        state, actions = resume.plan(seen, {SID}, state, at, cfg, set())
        assert [a.kind for a in actions] == ["reap", "launch_resume"]
        with Store() as store:
            store.ensure(SID, str(tmp_path))
            resume.apply_actions(actions, state, store, adapter, cfg)
        return state

    gate(code)
    for at in (now, now + 3_600_000):
        state = turn(state, at)
        entry = state.entries[SID]
        assert (entry.state, entry.attempts, entry.launched_at) == ("queued", 0, 0)
        assert resume._is_drained(state, now) and state.last_launch_at == 0
    assert not done and len(notes) == (0 if held == "offline" else 1)
    with Store() as store:
        row = store.get(SID)
        assert row is not None
        assert resume.will_auto_resume(row, adapter, cfg, state) is (held != "cold")

    gate(0)
    state = turn(state, now + 7_200_000)
    assert done == ["reap", "launch"] and state.entries[SID].fail_reason == ""
