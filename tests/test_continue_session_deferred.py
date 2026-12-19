"""``ccc continue-session``.

Start -P account pick, the wake-wait doorbell, deferred transfers and reboot reservations.
"""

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
    _as_successor,
    _authorize,
    _defer,
    _Harness,
    _hooks,
    _launch_cmd,
    _only_transfer,
    _source_gone,
)

from command_center import cli, continue_session, inflight
from command_center.adapters import claude as claude_adapter
from command_center.store import Store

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
