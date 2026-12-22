"""``ccc continue-session``.

The successor model, own-chain/unreadable-ps drains and withdraw-first failure paths.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import pytest
from adapterstub import _bg_bash_result, _bg_bash_use
from continuestub import (
    SID,
    _abort,
    _Adapter,
    _arm_await,
    _claim_after_never_started,
    _claim_inside_withdraw,
    _Clock,
    _group,
    _Harness,
    _opened_transfer,
    _outside,
    _target_row,
    _transfer,
    _transfers,
    _World,
)

from command_center import cli, continue_session, inflight
from command_center.adapters import claude as claude_adapter
from command_center.store import Store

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
    assert continue_session._job_model("claude-opus-4-8[1m]", None) == "opus-4.8"
    continue_session._notice_unknown_model("claude-opus-4-8[1m]", "opus-4.8", "opus-4.8")
    assert capsys.readouterr().err == ""


def test_a_synthetic_source_model_falls_back_with_a_notice(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-token observation (``<synthetic>``) is no model id: the default, said once."""
    _source_model("<synthetic>")
    assert harness.start() == 0
    err = capsys.readouterr().err
    assert "source model '<synthetic>' is not a model id; the successor runs on opus" in err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == "opus" and job.llm_exec == "opus"


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (("haiku-4.5", "haiku-4.5"), ("haiku-4.5", "haiku-4.5")),  # tp#2339: not the default
        (("haiku-4.5", "sonnet-5"), ("haiku-4.5", "sonnet-5")),  # each role keeps its own
        (("opus-5", "opus-5"), ("opus", "opus")),  # a retired row model: its replacement
        (("opus-5.5", "opus-5.5"), ("opus", "opus")),  # an old-default row: the floating opus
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
    assert job is not None and (job.llm_overseer, job.llm_exec) == ("sonnet-5", "opus")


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


@pytest.mark.parametrize(
    "observed", ["claude-opus-5", "claude-opus-5-5", "claude-opus-5-6", "claude-opus-5-7"]
)
def test_an_opus_5_transcript_model_relays_on_the_floating_opus(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    observed: str,
) -> None:
    """tp#1513 + tp#2032: a source on any Opus 5.x (even an unknown newer one) relays to a
    successor that launches ``--model opus``, the newest Opus, never the pinned old id."""
    _source_model("")
    _model_transcript(harness, observed)
    assert harness.start() == 0
    assert "notice: source model" not in capsys.readouterr().err
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.llm_overseer == job.llm_exec == "opus"
    assert _model_flag(_successor_argv(monkeypatch, target)) == "opus"


def test_an_opus_4_8_transcript_model_stays_pinned(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus 4.8 is a deliberate pin: its successor keeps ``claude-opus-4-8``."""
    _source_model("")
    _model_transcript(harness, "claude-opus-4-8")
    assert harness.start() == 0
    [target] = harness.launches
    assert _model_flag(_successor_argv(monkeypatch, target)) == "claude-opus-4-8"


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
        continue_session._job_model("fable-5.2", "<synthetic>")


@pytest.mark.parametrize(
    ("observed", "explicit", "expected"),
    [
        ("fable-5.2", None, "fable-5.2"),
        ("claude-fable-5-2", None, "fable-5.2"),
        ("claude-haiku-4-5-20251001", None, "haiku-4.5"),  # a raw known id maps too
        ("opus-5.5", None, "opus"),  # retired 5.5: the floating opus
        ("", None, "opus"),  # nothing observed: the default
        ("claude-brand-new-9", None, "claude-brand-new-9"),  # tp#2335: raw id kept
        ("nova-12.5-preview", None, "nova-12.5-preview"),
        ("<synthetic>", None, "opus"),  # no model id: the default
        ("opus-5", None, "opus"),  # retired: its replacement
        ("claude-opus-5", None, "opus"),
        ("claude-opus-5-6", None, "opus"),  # an Opus 5.x floats to the newest Opus
        ("claude-opus-4-8", None, "opus-4.8"),  # Opus 4.8 stays pinned
        ("fable-5.2", "claude-opus-5-7", "opus"),  # an explicit 5.x floats too
        ("claude-opus-4-8[1m]", None, "opus-4.8"),  # tp#2036: retired 1M id
        ("fable-5.2", "haiku-4.5", "haiku-4.5"),  # -O/-E wins
        ("fable-5.2", "claude-brand-new-9", "claude-brand-new-9"),
        ("fable-5.2", "claude-sonnet-5", "sonnet-5"),  # a known raw id maps to its label
    ],
)
def test_job_model_resolution(observed: str, explicit: str | None, expected: str) -> None:
    assert continue_session._job_model(observed, explicit) == expected


@pytest.mark.parametrize(
    ("observed", "explicit", "configured", "expected"),
    [
        ("", None, "haiku-4.5", "haiku-4.5"),  # tp#2339: nothing observed → the row's model
        ("", None, "claude-haiku-4-5-20251001", "haiku-4.5"),
        ("", None, "opus-5", "opus"),  # a retired row model: its replacement
        ("", None, "", "opus"),  # no row model either: the default
        ("fable-5.2", None, "haiku-4.5", "fable-5.2"),  # an observed model wins
        ("<synthetic>", None, "haiku-4.5", "opus"),  # non-token observed: the default
        ("", "sonnet-5", "haiku-4.5", "sonnet-5"),  # -O/-E wins over the row
    ],
)
def test_job_model_falls_back_to_the_configured_model(
    observed: str, explicit: str | None, configured: str, expected: str
) -> None:
    got = continue_session._job_model(observed, explicit, configured)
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
    from command_center import snapshot, terminal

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
    real_compose = continue_session._compose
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

_REAL_CHILDREN_MAP = claude_adapter._children_map


def _ps_times_out(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every ``ps`` read times out (V1 day 1: d475f00c, 22229e0c, 6c908c18, 5983da03)."""
    import subprocess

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
    use = _bg_bash_use("u-bsh1", "pylint big")
    result = _bg_bash_result("u-bsh1", "bsh1", "…")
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
    adapter = continue_session._adapter()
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
    from command_center import handoff_sweep
    from command_center.daemon import DaemonReport

    monkeypatch.setattr(handoff_sweep, "_start_live", lambda *_a: False)
    transfer = _transfer(tid)
    now = transfer.opened_at + continue_session.LAUNCH_GRACE_S * 1000 + 1
    report = DaemonReport()
    with Store() as store:
        sweep = handoff_sweep._Pass(store, {}, report, False, now, {})
        handoff_sweep._abort_dead(sweep, transfer, continue_session.SuccessorWatch())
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
    real = continue_session._checked_profile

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
