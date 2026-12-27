"""``ccc continue-session``.

Start -P account pick, the wake-wait doorbell, deferred transfers and reboot reservations.
"""
# pylint: disable=too-many-lines  # one stored handoff from defer to launch, gate and abort

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from adapterstub import _bg_bash_result, _bg_bash_use
from continuestub import (
    KEY,
    SID,
    _Adapter,
    _arm_await,
    _as_successor,
    _authorize,
    _by_hand,
    _defer,
    _Harness,
    _hooks,
    _launch_cmd,
    _only_transfer,
    _source_gone,
    _source_transcript,
    _state,
    _transfer,
)

from command_center import cli, cold_gate, continue_session, hooks, inflight
from command_center.adapters import claude as claude_adapter
from command_center.store import Store
from command_center.transfer_store import DEFERRED, Transfer

# ------------------------------------------------------------- start -P (tp#2877 B8)


class _Meter:
    """Per-account weekly readings (fresh, 30 s old) and a counting fake of the refresh."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        from command_center import usage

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
    from command_center import quota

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
    from command_center import config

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
    from command_center import config, quota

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
    use = _bg_bash_use("u-ww1", command)
    result = _bg_bash_result("u-ww1", "ww1", "…")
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

    real = continue_session._say_deferred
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
    from command_center import config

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


class _Gate:
    """The cold gate with a settable answer; it keeps what it was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
        self.code = code
        self.asked: list[tuple[str, str]] = []
        monkeypatch.setattr(cold_gate, "ask", self._ask)

    def _ask(self, session_id: str, config_dir: str = "") -> cold_gate.Answer:
        self.asked.append((session_id, config_dir))
        return cold_gate.Answer(self.code, "script not found" if self.code == "no_gate" else "")


def _stored(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """An authorized handoff of a source that is gone."""
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    return doc


@pytest.mark.parametrize(
    ("code", "transcript", "why"),
    [
        (cold_gate.COLD, True, "is cold"),
        (cold_gate.OFFLINE, True, "no network"),
        (cold_gate.NO_ANSWER, True, "script not found"),
        (cold_gate.START, False, "transcript was not found"),
    ],
)
def test_launch_without_a_yes_of_the_gate_starts_nothing(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    transcript: bool,
    why: str,
) -> None:
    """``launch`` started the successor of a cold source without asking anyone."""
    doc = _stored(harness, capsys, monkeypatch)
    tid = doc["transfer"]
    if not transcript:
        _source_transcript(harness).unlink()
    gate = _Gate(monkeypatch, code)
    before = _transfer(tid).to_dict()
    assert _launch_cmd(tid, "-j") == continue_session.EXIT_HELD == 75
    out = json.loads(capsys.readouterr().out)
    line = f"ccc continue-session launch -y {tid}"
    assert out["state"] == "authorized" and why in out["message"] and line in out["message"]
    assert _launch_cmd(tid) == 75
    err = capsys.readouterr().err
    assert line in err and "error:" not in err
    assert _transfer(tid).to_dict() == before and harness.launches == []
    _source_gone(harness, monkeypatch)  # with its transcript again, and warm: as before
    gate.code = cold_gate.START
    assert _launch_cmd(tid) == 0
    assert gate.asked[-1] == (SID, str(harness.work))
    assert harness.launches == [doc["target_session"]]


def test_launch_retry_asks_the_gate_until_the_draft_is_claimed(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry opened a second tab for a cold source; a claimed or accepted launch is only
    waited for and finalized, whatever the gate says."""
    doc = _stored(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    harness.accept_on_sleep = False
    assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
    assert _state(tid) == "opened"
    gate = _Gate(monkeypatch, cold_gate.COLD)
    assert _launch_cmd(tid, "-w", "0") == 75
    assert _state(tid) == "opened" and harness.launches == [target]
    with Store() as store:
        assert store.claim_draft(target)
    gate.asked.clear()
    assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
    with Store() as store:
        assert store.transition_transfer(tid, "accepted", 9)
    assert _launch_cmd(tid, "-w", "0") == 0
    assert _state(tid) == "finalized"
    assert not gate.asked and harness.launches == [target]


def test_launch_by_hand_starts_a_cold_source_once(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line the user types starts one successor, also when it is typed twice; none while
    the old session is open again."""
    doc = _stored(harness, capsys, monkeypatch)
    _by_hand(monkeypatch)
    gate = _Gate(monkeypatch, cold_gate.COLD)
    with monkeypatch.context() as reopened:
        reopened.setattr(continue_session, "_source_alive", lambda *_a: True)
        assert _launch_cmd(doc["transfer"], "-y") == 1
    assert _state(doc["transfer"]) == "authorized" and harness.launches == []
    assert _launch_cmd(doc["transfer"], "-y") == 0
    assert _launch_cmd(doc["transfer"], "-y") == 0
    assert harness.launches == [doc["target_session"]] and not gate.asked
    assert harness.gates == [False]  # nor does the tab ask


class _Tab:
    """The ``ccc start-job`` a launched tab runs; the claude it would become is counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from command_center import accounts

        self.started: list[list[str]] = []
        monkeypatch.setattr(accounts, "pin_environ", lambda *_a, **_k: None)
        monkeypatch.setattr("command_center.cli.os.execvp", self._exec)

    def _exec(self, _file: str, argv: list[str]) -> None:
        self.started.append(argv)

    @staticmethod
    def run(target: str, *extra: str) -> int:
        return cli.main(["start-job", "--no-grant", *extra, target])


def _dump() -> list[str]:
    with Store() as store:
        return list(store.conn.iterdump())


@pytest.mark.parametrize("state", ["prepared", "opened"])
@pytest.mark.parametrize(
    ("code", "transcript", "why"),
    [
        (cold_gate.COLD, True, "is cold"),
        (cold_gate.OFFLINE, True, "no network"),
        (cold_gate.NO_ANSWER, True, "script not found"),
        (cold_gate.START, False, "transcript was not found"),
    ],
)
def test_tab_without_a_yes_of_the_gate_claims_nothing(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    code: str,
    transcript: bool,
    why: str,
) -> None:
    """A tab that ran long after its launcher's question started a source gone cold."""
    from datetime import UTC, datetime

    from tpfake import FakeTp

    from command_center import reboot_reservations

    doc = _stored(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    tp = FakeTp(now=lambda: datetime.now(UTC))
    monkeypatch.setattr(reboot_reservations, "spawn_tp", tp.run)
    assert (
        reboot_reservations.Reservations()
        .reserve(transfer=tid, source=SID, target=target, generation="gen-1", role="clean")
        .ok
    )
    harness.accept_on_sleep = False
    tab = _Tab(monkeypatch)
    if state == "opened":
        assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
    else:  # the launcher was killed while its tab opened
        with monkeypatch.context() as patch:
            patch.setattr(harness, "launch_timeouts", None)
            with pytest.raises(AttributeError):
                _launch_cmd(tid, "-w", "0")
    assert _state(tid) == state and harness.gates == [True]
    gate = _Gate(monkeypatch, code)
    if not transcript:
        _source_transcript(harness).unlink()
    before, slots = _dump(), json.dumps(tp.slots, default=str)
    capsys.readouterr()
    assert tab.run(target, "--gate") == continue_session.EXIT_HELD
    err = capsys.readouterr().err
    assert why in err and f"  ccc continue-session launch -y {tid}\n" in err
    assert "Its tp items stay reserved until" in err
    assert _dump() == before and json.dumps(tp.slots, default=str) == slots
    assert not tab.started
    gate.asked.clear()
    _by_hand(monkeypatch)
    assert _launch_cmd(tid, "-y", "-w", "0") == continue_session.EXIT_WAITING
    assert harness.gates == [True, False] and harness.launches == [target, target]
    assert tab.run(target) == 0
    assert tab.run(target) == 1  # its draft is taken
    assert len(tab.started) == 1 and target in tab.started[0] and not gate.asked


def _one_clock(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wall clock of launch, store and daemon follows the harness's fake clock."""
    from command_center import handoff_sweep, models
    from command_center import store as store_module

    base = models.now_ms()

    def _now() -> int:
        return base + int(harness.clock * 1000)

    monkeypatch.setattr(continue_session, "_now_ms", _now)
    for module in (handoff_sweep, store_module):
        monkeypatch.setattr(module, "now_ms", _now)


@pytest.mark.parametrize("who", ["launch", "launch -j", "sweep prepared", "sweep opened"])
def test_unclaimed_launch_waits_again_and_the_typed_line_starts_it_once(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The waiting launch, or the daemon after it, failed the handoff of a held tab two
    minutes later; the typed line then found nothing to start."""
    from command_center import daemon

    doc = _stored(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    _one_clock(harness, monkeypatch)
    harness.accept_on_sleep = False
    tab = _Tab(monkeypatch)
    waits = _start_line(capsys, tid)
    if who.startswith("launch"):
        assert _launch_cmd(tid, *who.split()[1:]) == continue_session.EXIT_HELD
        assert harness.clock < continue_session.LAUNCH_GRACE_S + 10
        out, err = capsys.readouterr()
        text = f"{continue_session.UNCLAIMED_TEXT}\n{waits}"
        if who.endswith("-j"):
            answer = json.loads(out.splitlines()[-1])
            assert (answer["code"], answer["state"]) == (75, "authorized")
            assert answer["message"] + "\n" == text
        else:
            assert err == text
    else:
        if who.endswith("opened"):
            assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
        else:  # the launcher was killed while its tab opened
            with monkeypatch.context() as patch:
                patch.setattr(harness, "launch_timeouts", None)
                with pytest.raises(AttributeError):
                    _launch_cmd(tid, "-w", "0")
        assert _state(tid) == who.split()[1]
        harness.clock += continue_session.LAUNCH_GRACE_S + 1
        for _pass in range(2):
            with Store() as store:
                report = daemon.DaemonReport()
                daemon._run_handoff_finalize(store, {}, report, False)
            assert not report.handoff_aborted and not report.handoff_errors
    assert _state(tid) == "authorized" and harness.launches == [target]
    assert _start_line(capsys, tid) == waits
    assert tab.run(target, "--gate") == 1 and not tab.started  # the late tab
    harness.clock += 9 * 3600
    _by_hand(monkeypatch)
    _Gate(monkeypatch, cold_gate.COLD)
    assert _launch_cmd(tid, "-y", "-w", "4") == continue_session.EXIT_WAITING
    assert _state(tid) == "opened" and harness.launches == [target, target]
    assert tab.run(target) == 0 and tab.run(target) == 1
    assert len(tab.started) == 1
    harness.accept_on_sleep = True
    assert _launch_cmd(tid, "-y") == 0
    assert _state(tid) == "finalized" and harness.launches == [target, target]


@pytest.mark.parametrize("winner", ["claim", "another launch", "daemon"])
def test_launch_that_loses_the_step_back_follows_what_happened(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    winner: str,
) -> None:
    """A tab that claims, or a launch that takes over, right before the step back keeps the
    handoff; the waiting launch ends without failing it."""
    doc = _stored(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    _one_clock(harness, monkeypatch)
    harness.accept_on_sleep = False
    real = Store.wait_again
    steps: list[bool] = []

    def _late(store: Store, seen: Transfer, now: int) -> bool:
        if winner == "claim" and not steps:
            assert store.claim_draft(target)
        elif winner == "another launch":
            assert store.heartbeat_transfer(tid, 1, now + 1)
        elif winner == "daemon":
            assert real(store, seen, now)
        steps.append(real(store, seen, now))
        return steps[-1]

    monkeypatch.setattr(Store, "wait_again", _late)
    wait = continue_session.LAUNCH_GRACE_S + 6
    code = _launch_cmd(tid, "-w", str(wait))
    assert not any(steps) and harness.clock <= wait + 4  # it ends, whatever refuses the step
    if winner == "daemon":
        assert code == continue_session.EXIT_HELD and _state(tid) == "authorized"
    else:
        assert code == continue_session.EXIT_WAITING and _state(tid) == "opened"
        with Store() as store:
            row = store.get(target)
        assert row is not None and not row.archived and bool(row.draft) is (winner != "claim")
    assert harness.launches == [target]


def test_late_tab_next_to_a_new_one_asks_too_and_only_one_claims(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two tabs of two launches past the first check: both ask, one starts claude."""
    doc = _stored(harness, capsys, monkeypatch)
    target = doc["target_session"]
    harness.accept_on_sleep = False
    for _attempt in range(2):
        assert _launch_cmd(doc["transfer"], "-w", "0") == continue_session.EXIT_WAITING
    assert harness.gates == [True, True]
    tab = _Tab(monkeypatch)
    asked: list[str] = []

    def _ask(session_id: str, _config_dir: str = "") -> cold_gate.Answer:
        asked.append(session_id)
        if len(asked) == 1:  # the new tab runs through while the late one waits
            assert tab.run(target, "--gate") == 0
        return cold_gate.Answer(cold_gate.START)

    monkeypatch.setattr(cold_gate, "ask", _ask)
    assert tab.run(target, "--gate") == 1
    assert "already claimed" in capsys.readouterr().err
    assert asked == [SID, SID] and len(tab.started) == 1


@pytest.mark.parametrize(
    ("variable", "tty"),
    [
        ("CLAUDECODE", "foreground"),
        ("CLAUDE_CODE_SESSION_ID", "foreground"),
        ("AI_AUTOMATED", "foreground"),
        ("", "none"),
        ("", "background"),
    ],
)
def test_launch_by_hand_is_refused_for_automatic_callers(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    tty: str,
) -> None:
    """``-y`` must not let an agent, a job or a background shell pass the gate."""
    doc = _stored(harness, capsys, monkeypatch)
    before = _transfer(doc["transfer"]).to_dict()
    _by_hand(monkeypatch, tty)
    if variable:
        monkeypatch.setenv(variable, "1")
    assert _launch_cmd(doc["transfer"], "-y") == 1
    assert "-y/--by-hand is only for" in capsys.readouterr().err
    assert _transfer(doc["transfer"]).to_dict() == before and harness.launches == []


def _start_line(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    capsys.readouterr()
    assert cli.main(["continue-session", "status", "-l", *argv]) == 0
    return capsys.readouterr().out


def test_start_line_follows_the_state_of_the_handoff(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost tab lost the line; a started or given-up handoff must not show it again."""
    doc = _stored(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    line = f"  ccc continue-session launch -y {tid}\n"
    text = _start_line(capsys, tid)
    assert text.startswith(f"Session {SID[:8]} was closed with a handoff. Nothing has been")
    assert line in text and f"To give it up: ccc continue-session abort {tid}\n" in text
    assert "\nAccount: private. Folder: " in text
    assert "reserved until" not in text and "Only facts" not in text
    assert _start_line(capsys, "-s", SID) == _start_line(capsys) == text
    harness.accept_on_sleep = False
    assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
    assert _state(tid) == "opened" and _start_line(capsys, tid) == text
    with Store() as store:
        assert store.claim_draft(target)
    started = f"Already started as session {target[:8]}.\n"
    assert _start_line(capsys, tid) == _start_line(capsys, "-s", SID) == started
    assert _start_line(capsys) == "No handoff is waiting for its start.\n"


def test_start_line_of_two_waiting_reserved_and_aborted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a transfer only one line was shown; the reservation date and the abort
    reason were missing."""
    _tp, tid = _b5i_reserved(monkeypatch)
    other = "tb5i00000002"
    with Store() as store:
        store.create_transfer(
            Transfer(transfer_id=other, source_session=SID, prep_key="gen-b5i:other"),
            2,
            state=DEFERRED,
        )
        assert "not ready to start" in continue_session.start_line_text(
            store, store.get_transfer(other)
        )
        for ident, source in ((tid, B5I_SRC), (other, SID)):
            transfer = store.get_transfer(ident)
            assert transfer is not None
            receipt = {
                "generation": transfer.park_generation or "gen",
                "source_session": source,
                "pid": 1,
                "process_start": "x",
                "payload_digest": transfer.prompt_sha256,
            }
            store.conn.execute(
                "UPDATE transfers SET state = 'authorized', authorized_at = 5, "
                "exit_receipt = ? WHERE transfer_id = ?",
                (json.dumps(receipt), ident),
            )
        store.conn.commit()
    both = _start_line(capsys)
    assert f"launch -y {tid}\n" in both and f"launch -y {other}\n" in both
    assert both.count("Its tp items stay reserved until 2") == 1
    _b5i_abort(capsys, tid)
    assert _start_line(capsys, tid) == "Given up: test.\n"


def _held_by(tid: str) -> tuple[str, list[int], str]:
    """The state of the handoff, the await groups it holds and its reservation's release."""
    with Store() as store:
        reservation = store.reboot_reservation(tid)
        assert reservation is not None
        groups = [group.id for group in store.reserved_awaits(tid)]
    return _state(tid), groups, reservation.release_state


def _reserved_handoff(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """A ``deferred`` handoff that holds an await group and a reboot reservation."""
    doc = _defer(harness, capsys)
    tid, target = doc["transfer"], doc["target_session"]
    _arm_await(SID)
    with Store() as store:
        store.record_reservation_intent(tid, SID, target, "gen-1", "clean", 1)
    return tid, target


def _turn_ends() -> None:
    """The Stop hook of the old session."""
    assert hooks.handle_stop({"session_id": SID, "cwd": "/repo"}) == 0


@pytest.mark.parametrize("prompt", ["go on", "<task-notification>done</task-notification>"])
def test_completed_turn_of_the_old_session_ends_its_waiting_handoff(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    """The reopened old session worked on, and its outdated handoff could still be started
    next to it. A prompt alone, which may be blocked or fail, ends nothing."""
    tid, _target = _reserved_handoff(harness, capsys)
    _authorize(tid)
    _source_gone(harness, monkeypatch)
    before = _transfer(tid).to_dict()
    state, groups, _release = _held_by(tid)
    assert state == "authorized" and len(groups) == 1
    assert hooks.handle_user_prompt({"session_id": SID, "cwd": "/repo", "prompt": prompt}) == 0
    assert _transfer(tid).to_dict() == before
    assert _held_by(tid) == ("authorized", groups, "")
    _turn_ends()
    assert _held_by(tid) == ("failed", [], "pending")
    with Store() as store:
        group = store.get_await_group(groups[0])
    assert group is not None and (group.session_id, group.state) == (SID, "armed")
    assert _start_line(capsys, tid) == "Given up: the old session went on.\n"
    _by_hand(monkeypatch)
    assert _launch_cmd(tid, "-y") == 1
    assert harness.launches == []
    ended = _transfer(tid).to_dict()
    _turn_ends()  # the next turns find nothing to end
    assert _transfer(tid).to_dict() == ended


@pytest.mark.parametrize("case", ["deferred", "authorized after the turn", "store error"])
def test_stop_that_must_not_end_the_handoff_leaves_it_alone(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """The Stop of the turn that wrote the handoff could end it, and a locked store could
    fail the hook."""
    import sqlite3

    from command_center import config

    tid, _target = _reserved_handoff(harness, capsys)
    if case != "deferred":
        _authorize(tid)
    if case == "authorized after the turn":
        with Store() as store:
            store.conn.execute("UPDATE transfers SET authorized_at = ?", (4_000_000_000_000,))
            store.conn.commit()
    if case == "store error":

        def _locked(*_args: Any) -> bool:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(Store, "end_authorized", _locked)
    before, held = _transfer(tid).to_dict(), _held_by(tid)
    _turn_ends()
    assert _transfer(tid).to_dict() == before and _held_by(tid) == held
    log = config.app_home() / "events.log"
    logged = log.read_text(encoding="utf-8") if log.exists() else ""
    assert ("handoff-end-failed\tOperationalError" in logged) is (case == "store error")


@pytest.mark.parametrize("launched_before", [False, True])
@pytest.mark.parametrize("first", ["stop", "launch"])
def test_stop_against_a_launch_has_one_winner(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    launched_before: bool,
) -> None:
    """Each side has read ``authorized`` when the other one moves the handoff: a generic
    abort then failed the transfer of a successor that was already opening."""
    tid, target = _reserved_handoff(harness, capsys)
    _authorize(tid)
    _source_gone(harness, monkeypatch)
    harness.accept_on_sleep = False
    if launched_before:
        assert _launch_cmd(tid, "-w", "0") == continue_session.EXIT_WAITING
        with Store() as store:
            assert store.wait_again(_transfer(tid), 9)
        harness.launches.clear()
    groups = _held_by(tid)[1]
    codes: list[int] = []
    if first == "stop":
        move = Store.transition_transfer

        def _late_move(store: Store, transfer_id: str, to_state: str, now: int, **kw: Any) -> bool:
            if to_state == "prepared":
                _turn_ends()
            return move(store, transfer_id, to_state, now, **kw)

        monkeypatch.setattr(Store, "transition_transfer", _late_move)
        codes.append(_launch_cmd(tid, "-w", "0"))
    else:
        look = Store.deferred_transfer

        def _late_look(store: Store, source: str) -> Transfer | None:
            seen = look(store, source)
            codes.append(_launch_cmd(tid, "-w", "0"))
            return seen

        monkeypatch.setattr(Store, "deferred_transfer", _late_look)
        _turn_ends()
    with Store() as store:
        draft = store.get(target)
        claimed = store.claim_draft(target)
    if first == "stop":
        assert codes == [1] and _held_by(tid) == ("failed", [], "pending")
        assert harness.launches == [] and not claimed
        assert draft is None or draft.archived
    else:
        assert codes == [continue_session.EXIT_WAITING]
        assert _held_by(tid) == ("opened", groups, "") and len(groups) == 1
        assert harness.launches == [target] and claimed


def test_the_lookup_of_every_stop_uses_an_index() -> None:
    """A Stop without a handoff scanned the whole table of transfers."""
    with Store() as store:
        seen: list[str] = []
        store.conn.set_trace_callback(seen.append)
        assert store.deferred_transfer(SID) is None
        store.conn.set_trace_callback(None)
        plan = [str(row[3]) for row in store.conn.execute("EXPLAIN QUERY PLAN " + seen[0])]
    assert plan == ["SEARCH transfers USING INDEX idx_transfers_live_source (source_session=?)"]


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
    _authorize(doc["transfer"])  # the start line says that no handoff was written
    assert "Only facts were saved, the session wrote no handoff.\n" in _start_line(
        capsys, doc["transfer"]
    )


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


def test_a_deferred_successor_inherits_the_source_badge_and_an_aborted_one_nothing(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferred launch's accept stages the badge while the successor's tab is not known
    yet; the tab sync applies it once the tab is bound."""
    from titlestub import inherits, osc_writes, tab_row, titles

    from command_center import config, tabsymbol

    with Store() as store:  # the source's tab is closed: only its badge history is left
        store.update_fields(SID, tab_badge="🟫", tab_badge_gen="tty-ttys040-tsrc")
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    harness.accept_on_sleep = False  # the successor runs the real accept below
    _launch_cmd(doc["transfer"])
    new = _as_successor(monkeypatch, harness, doc["transfer"])
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", doc["transfer"]]) == 0
    with Store() as store:
        assert inherits(store, new) == [("pending", "")]  # no tab known at accept
        store.clear_draft(new)
        tab_row(store, new, "tty-ttys041-tnew")
    monkeypatch.setattr(config, "load_config", config.Config)
    writes = osc_writes(monkeypatch)
    with Store() as store:
        assert new in tabsymbol.sync_live(store)
        assert new in tabsymbol.sync_live(store)  # applied once, not again
        assert inherits(store, new) == [("applied", "tty-ttys041-tnew")]
    assert tabsymbol.read("tty-ttys041-tnew") == "🟫"
    assert [t.split(" ")[0] for t in titles(writes)] == ["🟫"]


def test_an_aborted_deferred_transfer_stages_no_badge(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    from titlestub import inherits

    doc = _defer(harness, capsys)
    assert cli.main(["continue-session", "abort", doc["transfer"], "-j"]) == 0
    with Store() as store:
        assert inherits(store, doc["target_session"]) == []
        assert store.conn.execute("SELECT COUNT(*) FROM badge_inherit").fetchone()[0] == 0
