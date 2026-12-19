"""CLI handler tests: AIM stamps and history, sub-goals and ``open-job``."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from clistub import (
    _args,
    _b5_home,
    _seed_two_sessions,
    _start_job_exec,
    _stub_open_tab,
)

from command_center import cli, models
from command_center.cli import cmd_check, cmd_subgoals
from command_center.store import Store


def test_b5_set_aim_by_defaults_to_user_and_accepts_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc set-aim`` stamps ``user`` by default, ``-b/--by tool`` stamps ``tool``."""
    db = _b5_home(tmp_path, monkeypatch)
    assert cli.main(["set-aim", "the user's aim", "--session", "s1"]) == 0
    assert cli.main(["set-aim", "relay audit note", "--session", "s1", "-b", "tool"]) == 0
    assert cli.main(["set-aim", "the user again", "--session", "s1", "--by", "user"]) == 0
    with Store(db) as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history("s1")] == [
            ("the user's aim", "user"),
            ("relay audit note", "tool"),
            ("the user again", "user"),
        ]
    with pytest.raises(SystemExit):  # `launch` is the hook's own stamp, not a CLI choice
        cli.main(["set-aim", "x", "--session", "s1", "--by", "launch"])


def test_tp1991_set_aim_under_ai_automated_defaults_to_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``AI_AUTOMATED`` and without ``--by`` the row is ``tool``; ``--by user`` wins."""
    db = _b5_home(tmp_path, monkeypatch)
    monkeypatch.setenv("AI_AUTOMATED", "1")
    assert cli.main(["set-aim", "an agent's aim", "--session", "s1"]) == 0
    assert cli.main(["set-aim", "told it is mine", "--session", "s1", "--by", "user"]) == 0
    with Store(db) as store:
        assert [(r.aim, r.set_by) for r in store.list_aim_history("s1")] == [
            ("an agent's aim", "tool"),
            ("told it is mine", "user"),
        ]


def test_b5_set_aim_first_passes_by_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``ccc set-aim --first`` stamps the row it rewrites with ``--by`` (default ``user``)."""
    db = _b5_home(tmp_path, monkeypatch)
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "launched aim", set_by=None)  # unstamped
        store.set_aim("s1", "second aim", set_by=None)
    assert cli.main(["set-aim", "restated", "--session", "s1", "--first"]) == 0
    with Store(db) as store:
        assert store.list_aim_history("s1")[0].set_by == "user"
    assert cli.main(["set-aim", "by a tool", "--session", "s1", "-f", "-b", "tool"]) == 0
    with Store(db) as store:
        history = store.list_aim_history("s1")
    assert [(r.aim, r.set_by) for r in history] == [("by a tool", "tool"), ("second aim", None)]


def test_b5_aim_history_prints_set_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ccc aim-history`` shows each revision's ``set_by``; a legacy row shows ``-``."""
    db = _b5_home(tmp_path, monkeypatch)
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "legacy aim", set_by=None)
        store.set_aim("s1", "user aim", set_by=models.AIM_SET_BY_USER)
        store.set_aim("s1", "tool aim", set_by=models.AIM_SET_BY_TOOL)
    capsys.readouterr()
    assert cli.main(["aim-history", "--session", "s1"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  ")]
    assert "·  -       legacy aim" in lines[0]
    assert "·  user    user aim" in lines[1]
    assert "·  tool    tool aim  ← current" in lines[2]


def test_tp2020_aim_history_resolves_a_sid_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``aim-history -s <prefix>`` shows the full sid's history; unknown/ambiguous exit 1."""
    db = _b5_home(tmp_path, monkeypatch)
    full = "abcd1234-0000-4000-8000-000000000001"
    with Store(db) as store:
        for sid in (
            full,
            "ffee0001-0000-4000-8000-000000000002",
            "ffee0002-0000-4000-8000-0000003",
        ):
            store.ensure(sid, cwd="/repo")
        store.set_aim(full, "the real aim", set_by=models.AIM_SET_BY_USER)
    capsys.readouterr()
    assert cli.main(["aim-history", "-s", full]) == 0
    expected = capsys.readouterr().out
    assert "the real aim" in expected
    assert cli.main(["aim-history", "-s", "abcd1234"]) == 0
    assert capsys.readouterr().out == expected
    assert cli.main(["aim-history", "-s", "abcd1234", "-j"]) == 0
    assert "the real aim" in capsys.readouterr().out
    assert cli.main(["aim-history", "-s", "deadbeef"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "no such session deadbeef" in captured.err
    assert cli.main(["aim-history", "-s", "ffee"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "ambiguous session id ffee" in captured.err


def _sg_args(items: list[str], **kw: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "session": "s1",
        "items": items,
        "list": False,
        "adaptive": False,
        "merge": False,
        "source": "user",
    }
    base.update(kw)
    return argparse.Namespace(**base)


def test_subgoals_adaptive_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    db = tmp_path / "command-center" / "state.db"

    assert cmd_subgoals(_sg_args(["alpha", "beta"], adaptive=True)) == 0
    with Store(db) as store:
        session = store.get("s1")
        assert session is not None and session.subgoals_adaptive is True  # --adaptive recorded
        beta = next(s for s in store.list_subgoals("s1") if s.text == "beta")
        store.set_subgoal_checked(beta.id, True)

    # --merge regeneration keeps beta's tick (unchanged wording), gamma is new.
    assert cmd_subgoals(_sg_args(["alpha", "beta", "gamma"], adaptive=True, merge=True)) == 0
    with Store(db) as store:
        got = {s.text: s.checked for s in store.list_subgoals("s1")}
    assert got == {"alpha": False, "beta": True, "gamma": False}


def test_check_drift_records_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import drift as drift_mod
    from command_center.cli import cmd_check_drift
    from command_center.models import drift_unresolved

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    # drift_check now defaults OFF (fresh-install INERT contract); this test exercises the
    # drift-recording feature, so opt in explicitly via the on-disk config.
    (tmp_path / "command-center" / "config.toml").write_text(
        "drift_check = true\n", encoding="utf-8"
    )
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("s1")
        store.set_aim("s1", "aim one concrete: pytest -q green")
        store.set_subgoals("s1", ["a", "b"], source="agent")  # history v1 (first, no drift)
        store.set_aim("s1", "aim two concrete: deploy smoke passes")  # AIM rev 2
        store.set_subgoals("s1", ["a", "c"], source="agent", merge=True)  # history v2 -> pending

    # Stub the impartial checker (no real LLM) — it flags medium drift.
    monkeypatch.setattr(
        drift_mod,
        "check_drift",
        lambda facts, model, **_k: {
            "severity": "medium",
            "drift": True,
            "reason": "dropped sub-goal b",
            "dimensions": {},
            "dropped": ["b"],
            "weakened": [],
        },
    )
    assert cmd_check_drift(argparse.Namespace(session="s1")) == 0
    with Store(db) as store:
        session = store.get("s1")
        assert session is not None and session.drift_severity == "medium"
        assert drift_unresolved(session) is True  # blue dot would show
        assert store.list_subgoal_history("s1")[-1].drift_severity == "medium"  # verdict on history


def test_subgoal_history_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_subgoal_history

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    db = tmp_path / "command-center" / "state.db"
    with Store(db) as store:
        store.ensure("s1")
        store.set_aim("s1", "aim one concrete: pytest -q green")
        store.set_subgoals("s1", ["a", "b"], source="agent")
        store.set_aim("s1", "aim two concrete: deploy smoke passes")
        store.set_subgoals("s1", ["a", "c"], source="agent", merge=True)
        history_id = store.latest_subgoal_history_id("s1")
        assert history_id is not None
        store.set_subgoal_history_drift(history_id, "medium", "dropped sub-goal b", "{}")
    capsys.readouterr()  # drain
    assert cmd_subgoal_history(argparse.Namespace(session="s1")) == 0
    out = capsys.readouterr().out
    assert "Sub-goal history" in out
    assert "drift:medium" in out and "from AIM v" in out


def test_uncheck_clears_the_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    _seed_two_sessions(tmp_path).close()

    assert cmd_check(_args(position=2, session="sess-a")) == 0
    assert cmd_check(_args(position=2, session="sess-a", uncheck=True)) == 0
    with Store(tmp_path / "command-center" / "state.db") as store:
        assert all(not s.checked for s in store.list_subgoals("sess-a"))


def test_open_job_opens_a_tab_for_a_valid_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-open", "/Users/x/repo", "Migrate tickets")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="job-open")) == 0
    assert calls == ["job-open"]  # routed through the SAME helper the TUI's r uses
    assert "opening future job" in capsys.readouterr().out


def test_open_job_rejects_unknown_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="nope")) == 1
    assert not calls  # never opened a tab
    assert "no such job" in capsys.readouterr().err


def test_open_job_rejects_non_draft_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("live-sess", cwd="/Users/x/repo")  # a normal (non-draft) session
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="live-sess")) == 1
    assert not calls
    assert "not a future job" in capsys.readouterr().err


def test_open_job_rejects_archived_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-archived", "/Users/x/repo", "Old idea")
    store.update_fields("job-archived", archived=True)
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="job-archived")) == 1
    assert not calls
    assert "archived" in capsys.readouterr().err


def _write_job_file(tmp_path: Path, session_id: str, aim: str = "Do the thing") -> Path:
    """A real future-job markdown file (as the in-note button passes to --file)."""
    from command_center import future_files

    path = tmp_path / f"{future_files.display_hash(session_id)}-job.md"
    path.write_text(
        future_files.serialize(session_id=session_id, aim=aim, repo="home/ccc"),
        encoding="utf-8",
    )
    return path


def test_open_job_from_file_reads_session_id_and_opens_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    sid = "8442ec48-2890-4b41-8315-0f12df96077c"
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(sid, "/Users/x/repo", "Migrate tickets")
    store.close()
    calls = _stub_open_tab(monkeypatch)
    job_file = _write_job_file(tmp_path, sid)

    assert cmd_open_job(argparse.Namespace(session_id=None, file=str(job_file))) == 0
    assert calls == [sid]  # session_id came from the file's frontmatter
    assert "opening future job" in capsys.readouterr().out


def test_open_job_rejects_both_id_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)
    job_file = _write_job_file(tmp_path, "8442ec48-2890-4b41-8315-0f12df96077c")

    assert cmd_open_job(argparse.Namespace(session_id="8442", file=str(job_file))) == 1
    assert not calls
    assert "not both" in capsys.readouterr().err


def test_open_job_rejects_neither_id_nor_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id=None, file=None)) == 1
    assert not calls
    assert "session_id or --file" in capsys.readouterr().err


def test_open_job_file_without_session_id_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)
    bad = tmp_path / "no-frontmatter.md"
    bad.write_text("just some text, no session_id", encoding="utf-8")

    assert cmd_open_job(argparse.Namespace(session_id=None, file=str(bad))) == 1
    assert not calls
    assert "no session_id" in capsys.readouterr().err


def test_open_job_file_missing_path_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    calls = _stub_open_tab(monkeypatch)

    missing = str(tmp_path / "does-not-exist.md")
    assert cmd_open_job(argparse.Namespace(session_id=None, file=missing)) == 1
    assert not calls
    assert "cannot read" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# unique-prefix job-id resolution (`ccc start-job ad2096c4` where ad2096c4 is the
# 8-char id shown by `ccc jobs`) — routed through the shared store.resolve_job_id.
# --------------------------------------------------------------------------- #
_UUID_A = "ad2096c4-0000-4000-8000-000000000001"


_UUID_B = "ad2096c4-0000-4000-8000-000000000002"  # shares the 8-char display prefix with A


_UUID_C = "be317d55-0000-4000-8000-000000000003"


def test_open_job_resolves_a_unique_id_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_C, "/Users/x/repo", "Only one with this prefix")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # `be317d55` is a unique prefix → resolves to the full UUID and opens its tab.
    assert cmd_open_job(argparse.Namespace(session_id="be317d55")) == 0
    assert calls == [_UUID_C]  # the tab opened for the full id, not the prefix
    assert "opening future job" in capsys.readouterr().out


def test_open_job_exact_full_id_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.create_draft(_UUID_B, "/Users/x/repo", "Job B")  # shares A's 8-char prefix
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # An exact full id wins outright even though B shares its 8-char display prefix.
    assert cmd_open_job(argparse.Namespace(session_id=_UUID_A)) == 0
    assert calls == [_UUID_A]
    assert "opening future job" in capsys.readouterr().out


def test_open_job_ambiguous_prefix_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.create_draft(_UUID_B, "/Users/x/repo", "Job B")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    # `ad2096` is a prefix of BOTH A and B → ambiguous, no tab opened.
    assert cmd_open_job(argparse.Namespace(session_id="ad2096")) == 1
    assert not calls
    assert "ambiguous job id ad2096" in capsys.readouterr().err


def test_open_job_unknown_prefix_reports_no_such_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center.cli import cmd_open_job

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_A, "/Users/x/repo", "Job A")
    store.close()
    calls = _stub_open_tab(monkeypatch)

    assert cmd_open_job(argparse.Namespace(session_id="ffffffff")) == 1
    assert not calls
    assert "no such job" in capsys.readouterr().err


def test_start_job_resolves_a_unique_id_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported bug: `ccc start-job <8-char>` must launch, not error 'no such job'."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_INTERNAL", "1")  # suppress any detached ccc spawn
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(_UUID_C, "/no/such/dir", "Do the thing", prompt="run it")
    store.close()

    argv, _stdin = _start_job_exec(monkeypatch, session_id="be317d55")
    # The full UUID (not the prefix) reaches the `claude --session-id` argv.
    assert _UUID_C in argv
    assert "be317d55" not in argv
