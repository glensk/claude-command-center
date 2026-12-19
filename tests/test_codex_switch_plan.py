"""Codex ``/switch``: planning end to end and the weekly seat rota."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from codexswitchstub import (
    META,
    RELATIVE,
    THREAD,
    USER,
    _configure_rota,
    _fake_procargs,
    _hook,
    _prepare,
    _rota_entry,
    _table,
    _write,
)

from command_center import codex_switch as cs
from command_center.snapshot import PsRow

pytestmark = pytest.mark.usefixtures("_records_under_tmp")


# --------------------------------------------------------------------------- #
# planning end to end (hermetic)
# --------------------------------------------------------------------------- #


def test_plan_switch_picks_the_oracles_best_other_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])  # private held → not listed
    plan = cs.plan_switch(_hook(tmp_path), "", start_pid=500, table=_table())
    assert (plan.source.label, plan.target.label, plan.codex_pid) == ("default", "de", 300)
    record = plan.record
    assert record.options == ["-C", "/repo", "-m", "gpt-5.6-sol"]
    assert record.env == {"AI_PUSH_LOCAL_ONLY": "1"}
    assert record.transcript == str(RELATIVE)
    assert (record.source_home, record.target_home) == (
        str(tmp_path / ".codex"),
        str(tmp_path / ".codex-de"),
    )
    assert plan.env_names == ("AI_PUSH_LOCAL_ONLY",)
    assert plan.target_note == ""
    # the hook runs under the TUI: the tab hints are the hook's own environment
    monkeypatch.setenv("ITERM_SESSION_ID", "w1t6p0:HOOK")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    plan = cs.plan_switch(_hook(tmp_path), "", start_pid=500, table=_table())
    assert plan.tab_env == {"TMUX_PANE": "", "ITERM_SESSION_ID": "w1t6p0:HOOK"}


def test_plan_switch_under_the_app_server_daemon_finds_the_tui_by_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 0.179 runs the hook under its shared app-server daemon (no tty): the switch
    resolved the daemon as "the codex" and refused it as not in the foreground."""
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    home = {"CODEX_HOME": str(tmp_path / ".codex"), "PATH": "/bin"}
    tui_env = {**home, "PWD": "/repo", "ITERM_SESSION_ID": "w1t6p0:TUI"}
    args = {
        300: ("/x/codex", ["codex", "-m", "gpt-5.6-sol"], tui_env),
        800: ("/x/codex", ["codex"], {**home, "PWD": "/elsewhere"}),
        810: ("/x/codex", ["codex", "-C", "/repo"], {"CODEX_HOME": str(tmp_path / ".codex-de")}),
        100: ("/bin/zsh", ["-zsh"], {"PATH": "/bin"}),
    }
    monkeypatch.setattr(cs, "procargs", _fake_procargs(args))
    monkeypatch.setenv("ITERM_SESSION_ID", "w1t6p0:DAEMON")  # the daemon's stale tab
    daemon = "/x/bin/codex app-server --listen unix:// --managed-daemon"
    table = {
        **_table(),
        300: PsRow(ppid=100, tty="ttys006", stat="S+", command="codex -m gpt-5.6-sol"),
        700: PsRow(ppid=1, tty="??", stat="Ss", command=daemon),
        710: PsRow(ppid=700, tty="??", stat="S", command="python3 hooks/codex-switch-hook.py"),
        720: PsRow(ppid=710, tty="??", stat="S", command="ccc codex-switch"),
        800: PsRow(ppid=1, tty="ttys007", stat="S+", command="codex"),
        810: PsRow(ppid=1, tty="ttys008", stat="S+", command="codex -C /repo"),
        820: PsRow(ppid=1, tty="ttys009", stat="S", command="codex"),  # background job
    }
    for pid in (400, 500):
        del table[pid]
    plan = cs.plan_switch(_hook(tmp_path), "de", start_pid=720, table=table)
    assert plan.codex_pid == 300
    assert plan.record.options == ["-C", "/repo", "-m", "gpt-5.6-sol"]
    assert plan.tab_env["ITERM_SESSION_ID"] == "w1t6p0:TUI"
    # a second TUI on the same seat in the same cwd: ambiguous, refused
    table[900] = PsRow(ppid=1, tty="ttys010", stat="S+", command="codex")
    args[900] = ("/x/codex", ["codex", "-C", "/repo"], {**home, "PWD": "/tmp"})
    with pytest.raises(cs.SwitchError, match=r"2 foreground codex TUIs \(pids 300, 900\)"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=720, table=table)
    # … unless exactly one of them names the thread in its argv
    args[900] = ("/x/codex", ["codex", "resume", THREAD], {**home, "PWD": "/repo"})
    table[900] = PsRow(ppid=1, tty="ttys010", stat="S+", command=f"codex resume {THREAD}")
    assert cs.plan_switch(_hook(tmp_path), "de", start_pid=720, table=table).codex_pid == 900
    # no TUI holds the thread at all
    for pid in (300, 900):
        del table[pid]
    with pytest.raises(cs.SwitchError, match="no foreground codex TUI on a terminal matches"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=720, table=table)


def test_plan_switch_explicit_seat_needs_force_when_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    with pytest.raises(cs.SwitchError, match=r"not available per ccc's seat oracle.*/switch gl!"):
        cs.plan_switch(_hook(tmp_path), "gl", start_pid=500, table=_table())
    plan = cs.plan_switch(_hook(tmp_path), "gl", force=True, start_pid=500, table=_table())
    assert plan.target.label == "private"
    assert "forced past" in plan.target_note


def test_plan_switch_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    table = _table()
    with pytest.raises(cs.SwitchError, match="already runs on seat 'default'"):
        cs.plan_switch(_hook(tmp_path), "work", start_pid=500, table=table)
    with pytest.raises(cs.SwitchError, match="unknown seat"):
        cs.plan_switch(_hook(tmp_path), "nope", start_pid=500, table=table)
    with pytest.raises(cs.SwitchError, match="could not find the codex process"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=200, table=table)
    background = dict(table)
    background[300] = PsRow(ppid=200, tty="ttys006", stat="S", command="codex prompt")
    with pytest.raises(cs.SwitchError, match="not the foreground process"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=background)
    with pytest.raises(cs.SwitchError, match="names no thread id"):
        cs.plan_switch(cs.HookInput("", "", "/repo", " /switch"), "de", start_pid=500, table=table)
    with pytest.raises(cs.SwitchError, match="no usable transcript_path"):
        cs.plan_switch(
            cs.HookInput(THREAD, "/nope/sessions/1/2/3/r.jsonl", "/repo", ""),
            "de",
            start_pid=500,
            table=table,
        )
    cs.mark_pending(THREAD, "0123456789abcdef")
    with pytest.raises(cs.SwitchError, match="already in flight"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=table)
    cs.clear_pending(THREAD)
    (tmp_path / ".codex-de" / "auth.json").unlink()
    with pytest.raises(cs.SwitchError, match="not logged in"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=table)


def test_plan_switch_refuses_a_codex_home_disagreement_and_unregistered_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    monkeypatch.setattr(
        cs,
        "procargs",
        _fake_procargs({300: ("/x/codex", ["codex"], {"CODEX_HOME": str(tmp_path / ".codex-de")})}),
    )
    with pytest.raises(cs.SwitchError, match="refusing to guess which seat"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=_table())
    other = tmp_path / ".codex-other"
    _write(other, [META, USER])
    hook = cs.HookInput(THREAD, str(other / RELATIVE), "/repo", " /switch")
    with pytest.raises(cs.SwitchError, match="not a registered seat"):
        cs.plan_switch(hook, "de", start_pid=500, table=_table())


def test_plan_switch_profile_and_sqlite_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    monkeypatch.setattr(
        cs,
        "procargs",
        _fake_procargs(
            {300: ("/x/codex", ["codex", "-p", "rev"], {"CODEX_HOME": str(tmp_path / ".codex")})}
        ),
    )
    (tmp_path / ".codex" / "rev.config.toml").write_text("a = 1\n", encoding="utf-8")
    with pytest.raises(cs.SwitchError, match="profile 'rev' has no"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=_table())
    (tmp_path / ".codex-de" / "rev.config.toml").write_text("a = 1\n", encoding="utf-8")
    assert cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=_table()).record.options == [
        "-C",
        "/repo",
        "-p",
        "rev",
    ]
    conn = sqlite3.connect(tmp_path / ".codex-de" / "state_5.sqlite")
    conn.execute("create table threads (id text primary key, rollout_path text not null)")
    conn.execute("insert into threads values (?, ?)", (THREAD, "/elsewhere.jsonl"))
    conn.commit()
    conn.close()
    with pytest.raises(cs.SwitchError, match="different rollout"):
        cs.plan_switch(_hook(tmp_path), "de", start_pid=500, table=_table())


def test_run_switch_blocks_a_refusal_and_stays_silent_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    monkeypatch.setattr("command_center.terminal.ps_table", _table)
    payload = tmp_path / "hook.json"
    payload.write_text(
        json.dumps(
            {
                "session_id": THREAD,
                "transcript_path": _hook(tmp_path).transcript_path,
                "cwd": "/repo",
                "prompt": " /switch nope",
            }
        ),
        encoding="utf-8",
    )
    args = SimpleNamespace(input=str(payload), target="", dry_run=False, pid=500)
    assert cs.run_switch(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "unknown seat 'nope'" in out["reason"]
    payload.write_text(
        json.dumps({"session_id": THREAD, "prompt": "fix the tests"}), encoding="utf-8"
    )
    assert cs.run_switch(args) == 0
    assert capsys.readouterr().out == ""


def test_run_switch_dry_run_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    monkeypatch.setattr("command_center.terminal.ps_table", _table)
    payload = tmp_path / "hook.json"
    payload.write_text(
        json.dumps(
            {
                "session_id": THREAD,
                "transcript_path": _hook(tmp_path).transcript_path,
                "cwd": "/repo",
                "prompt": " /switch",
            }
        ),
        encoding="utf-8",
    )
    assert cs.run_switch(SimpleNamespace(input=str(payload), target="", dry_run=True, pid=500)) == 0
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert reason.startswith("DRY RUN") and f"resume {THREAD}" in reason
    assert "carrying AI_PUSH_LOCAL_ONLY" in reason and "=1" not in reason  # names, never values
    # no tab → refused, nothing spawned, no record
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    spawned: list[list[str]] = []

    def _spawn(argv: list[str]) -> bool:
        spawned.append(argv)
        return True

    monkeypatch.setattr("command_center.spawn.spawn_ccc", _spawn)
    assert (
        cs.run_switch(SimpleNamespace(input=str(payload), target="", dry_run=False, pid=500)) == 0
    )
    assert "no iTerm tab or tmux pane" in json.loads(capsys.readouterr().out)["reason"]
    assert not spawned and not list(cs.record_dir().glob("*.json"))
    # a tab → record written, relauncher spawned, pending marker set
    monkeypatch.setenv("ITERM_SESSION_ID", "w1t6p0:ABC")
    assert (
        cs.run_switch(SimpleNamespace(input=str(payload), target="", dry_run=False, pid=500)) == 0
    )
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert reason.startswith("⇄ switching this thread to seat de")
    argv = spawned[0]
    assert argv[0] == "codex-switch-now"
    token = argv[argv.index("--token") + 1]
    assert cs.read_record(token).thread_id == THREAD
    assert argv[argv.index("--pid") + 1] == "300"
    assert argv[argv.index("--hook-pid") + 1] == str(os.getppid())
    assert argv[argv.index("--iterm") + 1] == "w1t6p0:ABC"
    assert cs.pending_token(THREAD) == token
    # a second /switch while that one is in flight is refused
    assert (
        cs.run_switch(SimpleNamespace(input=str(payload), target="", dry_run=False, pid=500)) == 0
    )
    assert "already in flight" in json.loads(capsys.readouterr().out)["reason"]
    assert len(spawned) == 1


def test_run_switch_drops_an_inherited_iterm_id_in_a_ghostty_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Ghostty tab opened from an iTerm shell inherits ``$ITERM_SESSION_ID``: the live
    backend wins, so the relauncher gets no iTerm id and types into the tab by its tty."""
    _prepare(tmp_path, monkeypatch, ["default", "de"])
    monkeypatch.setattr("command_center.terminal.ps_table", _table)
    monkeypatch.setattr("command_center.terminal.hosting_backend", lambda _p, _t: "ghostty")
    monkeypatch.setattr(
        "command_center.terminal.tty_input_target", lambda _p, _t: ("ghostty", "/dev/ttys006", "")
    )
    monkeypatch.setenv("ITERM_SESSION_ID", "w1t6p0:STALE")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    payload = tmp_path / "hook.json"
    hook = {"session_id": THREAD, "transcript_path": _hook(tmp_path).transcript_path}
    payload.write_text(json.dumps({**hook, "cwd": "/repo", "prompt": "/switch"}), "utf-8")
    spawned: list[list[str]] = []

    def _spawn(argv: list[str]) -> bool:
        spawned.append(argv)
        return True

    monkeypatch.setattr("command_center.spawn.spawn_ccc", _spawn)
    args = SimpleNamespace(input=str(payload), target="", dry_run=False, pid=500)
    assert cs.run_switch(args) == 0
    assert json.loads(capsys.readouterr().out)["reason"].startswith("⇄ switching")
    assert len(spawned) == 1
    assert spawned[0][spawned[0].index("--iterm") + 1] == ""


def test_tty_free_of_codex_matches_the_program_not_a_mention() -> None:
    busy = _table()
    assert cs.tty_free_of_codex("ttys006", busy) is False  # codex still on it
    for pid in (300, 350, 400, 500):
        del busy[pid]
    assert cs.tty_free_of_codex("ttys006", busy) is False  # tp in the foreground
    del busy[200]
    busy[100] = PsRow(ppid=1, tty="ttys006", stat="Ss+", command="-zsh")
    assert cs.tty_free_of_codex("/dev/ttys006", busy) is True
    assert cs.tty_free_of_codex("", busy) is False


# --------------------------------------------------------------------------- #
# the weekly seat rota (codex_seat_rota): the oracle's verdict, and the override
# --------------------------------------------------------------------------- #


def test_plan_switch_skips_a_seat_on_somebody_elses_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The automatic pick never lands on a seat whose week belongs to a colleague."""
    real_ranked = cs.ranked_labels
    _prepare(tmp_path, monkeypatch, [])
    monkeypatch.setattr(cs, "ranked_labels", real_ranked)  # the REAL oracle decides
    _configure_rota(tmp_path, _rota_entry("private", "alice,bob"))
    assert cs.ranked_labels()[0] == ["default", "de"]  # private is off-week
    plan = cs.plan_switch(_hook(tmp_path), "", start_pid=500, table=_table())
    assert plan.target.label == "de"
    assert plan.target_note == ""


def test_forced_switch_note_names_the_rota_not_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`<seat>!` stays the human override — and records WHICH block it overrode."""
    real_ranked = cs.ranked_labels
    _prepare(tmp_path, monkeypatch, [])
    monkeypatch.setattr(cs, "ranked_labels", real_ranked)
    _configure_rota(tmp_path, _rota_entry("private", "alice,bob"))
    with pytest.raises(cs.SwitchError, match="not available per ccc's seat oracle"):
        cs.plan_switch(_hook(tmp_path), "gl", start_pid=500, table=_table())
    plan = cs.plan_switch(_hook(tmp_path), "gl", force=True, start_pid=500, table=_table())
    assert plan.target.label == "private"
    assert plan.target_note.startswith("forced past ccc's seat oracle on 'private' (rota: ")
    assert " used by alice)" in plan.target_note


def test_seat_blocker_reads_the_rows_own_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold keeps saying "hold", an unblocked seat says nothing — no rota wording leak."""
    from command_center import quota

    _prepare(tmp_path, monkeypatch, [])
    _configure_rota(tmp_path, _rota_entry("private", "alice,bob"))
    quota.record_block(
        "codex:de",
        blocked_until=int(time.time()) + 3600,
        kind=quota.KIND_HOLD,
        reason="de reserved",
    )
    assert cs.seat_blocker("de") == "hold: de reserved"
    assert cs.seat_blocker("default") == ""  # eligible → no reason to name
