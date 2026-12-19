"""Snapshot restore: layout trees, delivery, shell polls, window building and resume blockers."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from snapshotstub import (
    _NO_BLOCKERS,
    _build,
    _doc,
    _live,
    _pane,
    _panes,
    _snapshot_of,
    _window,
)

from command_center import snapshot
from command_center.models import LiveSession


# --------------------------------------------------------------------------- #
# The split executor (fake iTerm sessions)
# --------------------------------------------------------------------------- #
class FakeSession:
    """A stand-in iTerm session that records its splits, sent text and renames."""

    def __init__(self, name: str, log: list[str], fail_send: bool = False) -> None:
        self.name = name
        self.log = log
        self.sent: list[str] = []
        self.renamed: str | None = None
        self.injected: list[bytes] = []
        self.fail_send = fail_send
        self._splits = 0

    async def async_split_pane(self, vertical: bool = False) -> FakeSession:
        self._splits += 1
        child = FakeSession(f"{self.name}.{'v' if vertical else 'h'}{self._splits}", self.log)
        self.log.append(f"{self.name} -{'V' if vertical else 'H'}-> {child.name}")
        return child

    async def async_send_text(self, text: str) -> None:
        if self.fail_send:
            raise RuntimeError("pane died")
        self.sent.append(text)

    async def async_get_variable(self, name: str) -> str:
        del name
        # An idle shell until text is typed (_await_shell settles at once); then the
        # typed program owns the foreground (_await_program returns at once).
        return "prog" if self.sent else "zsh"

    async def async_set_name(self, name: str) -> None:
        self.renamed = name

    async def async_inject(self, data: bytes) -> None:
        self.injected.append(data)


async def _split(session: object, vertical: bool) -> object:
    return await session.async_split_pane(vertical=vertical)  # type: ignore[attr-defined]


def _leaf(tag: str) -> snapshot.PaneAction:
    return snapshot.PaneAction(command=f"echo {tag}", kind="shell", title=tag, cwd="/x")


def test_layout_tree_chains_splits_so_children_keep_their_order() -> None:
    """Each new pane is split off the PREVIOUS one — that is what preserves order."""
    log: list[str] = []
    root = FakeSession("root", log)
    node = snapshot.PlanNode("vertical", [_leaf("a"), _leaf("b"), _leaf("c")])
    leaves = asyncio.run(snapshot.layout_tree(node, root, _split))
    assert [a.title for a, _ in leaves] == ["a", "b", "c"]
    assert [s.name for _, s in leaves] == ["root", "root.v1", "root.v1.v1"]
    assert log == ["root -V-> root.v1", "root.v1 -V-> root.v1.v1"]


def test_layout_tree_recurses_into_nested_splitters() -> None:
    log: list[str] = []
    root = FakeSession("root", log)
    node = snapshot.PlanNode(
        "vertical",
        [_leaf("a"), snapshot.PlanNode("horizontal", [_leaf("b"), _leaf("c")])],
    )
    leaves = asyncio.run(snapshot.layout_tree(node, root, _split))
    assert [a.title for a, _ in leaves] == ["a", "b", "c"]
    assert log == ["root -V-> root.v1", "root.v1 -H-> root.v1.h1"]


def test_layout_tree_of_a_single_pane_never_splits() -> None:
    log: list[str] = []
    root = FakeSession("root", log)
    leaves = asyncio.run(snapshot.layout_tree(_leaf("solo"), root, _split))
    assert not log and [s.name for _, s in leaves] == ["root"]


def test_deliver_types_commands_and_falls_back_to_pane_names_for_every_kind() -> None:
    """A snapshot without tab titles renames each pane — Claude panes too (tp#1317):
    they launch with CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1, so nothing overwrites it."""
    log: list[str] = []
    shell, claude = FakeSession("s", log), FakeSession("c", log)
    actions = [
        snapshot.PaneAction(command="cd /x", kind="shell", title="notes"),
        snapshot.PaneAction(command="claude --resume z", kind="claude", title="app"),
    ]
    failures = asyncio.run(snapshot._deliver([(actions[0], shell), (actions[1], claude)]))
    assert failures == []
    assert shell.sent == ["cd /x\n"] and shell.renamed == "notes"
    assert claude.sent == ["claude --resume z\n"] and claude.renamed == "app"


class TitledTab:
    """A live tab that records ``async_set_title``."""

    def __init__(self) -> None:
        self.title: str | None = None

    async def async_set_title(self, title: str) -> None:
        self.title = title


def test_deliver_restores_a_tab_title_the_way_it_was_set() -> None:
    log: list[str] = []
    auto, override = FakeSession("a", log), FakeSession("o", log)
    tab = TitledTab()
    actions = [
        snapshot.PaneAction(
            command="claude --resume z", kind="claude", title="solarized", tab_title="🟤 dot"
        ),
        snapshot.PaneAction(
            command="cd /x",
            kind="shell",
            title="tp",
            tab_title="💠 a\\b",
            tab_title_override=True,
            tab_title_format="💠 a\\\\b",
            tab=tab,
        ),
    ]
    assert asyncio.run(snapshot._deliver([(actions[0], auto), (actions[1], override)])) == []
    # OSC 1 into the pane (never the profile-derived pane name), like iterm-set-tabtitle.py
    assert auto.injected == ["\033]1;🟤 dot\007".encode()] and auto.renamed is None
    # a tab-level override goes back on the tab, backslash-escaped for interpolation
    assert tab.title == "💠 a\\\\b" and not override.injected and override.renamed is None


def test_deliver_titles_a_claude_pane_only_after_its_program_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Injected before `cd … && claude` ran, the shell's own title hook would win."""
    monkeypatch.setattr(snapshot, "_TITLE_WAIT_TIMEOUT", 1.0)
    log: list[str] = []
    calls: list[str] = []

    class Pane(FakeSession):
        async def async_get_variable(self, name: str) -> str:
            job = "prog" if self.sent else "zsh"
            calls.append(job)
            return job

        async def async_inject(self, data: bytes) -> None:
            calls.append("inject")
            await super().async_inject(data)

    pane = Pane("p", log)
    action = snapshot.PaneAction(command="claude --resume z", kind="claude", tab_title="T")
    assert asyncio.run(snapshot._deliver([(action, pane)])) == []
    assert calls[-2:] == ["prog", "inject"]


def test_a_failed_title_is_a_warning_not_a_failed_restore(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Broken(FakeSession):
        async def async_inject(self, data: bytes) -> None:
            raise RuntimeError("gone")

    action = snapshot.PaneAction(command="cd /x", kind="shell", cwd="/x", tab_title="T")
    assert asyncio.run(snapshot._deliver([(action, Broken("b", []))])) == []
    assert "warning: title of the shell pane in /x not restored: gone" in capsys.readouterr().err


def test_an_interpolated_tab_override_round_trips_as_its_expression(tmp_path: Path) -> None:
    raw = _window({"pane": _pane("P1", "/dev/ttys002", None)})
    raw["tabs"][0].update(
        title="shown now", title_override="shown now", title_format="\\(session.name)"
    )
    (tab,) = snapshot.windows_from_json(_build([raw]))[0].tabs
    assert (tab.title, tab.title_override, tab.title_format) == (
        "shown now",
        True,
        "\\(session.name)",
    )
    tab.tree = snapshot.SnapPane(kind="shell", cwd=str(tmp_path))
    doc = snapshot.windows_to_json([snapshot.SnapWindow(tabs=[tab])], "2026-10-27T10:10:35+01:00")
    (action,) = snapshot.plan_actions(snapshot.build_plan(doc, set(), _NO_BLOCKERS, []))
    assert action.tab_title_format == "\\(session.name)"  # set back as-is, not escaped


def test_osc_title_strips_control_characters() -> None:
    assert snapshot.osc_title("a\x07b\nc\x1b\x9cd") == b"\x1b]1;abcd\x07"


def test_capture_records_the_tab_title_and_prefers_it_in_dry_run() -> None:
    raw = _window({"pane": _pane("P1", "/dev/ttys002", None, name="solarized")})
    raw["tabs"][0].update(title="🟤 dotfiles", title_override="")
    raw2 = _window({"pane": _pane("P2", "/dev/ttys002", None)})
    raw2["tabs"][0].update(title="💠 mac work", title_override="💠 mac work")
    data = _build([raw, raw2])
    tabs = [t for w in snapshot.windows_from_json(data) for t in w.tabs]
    assert [(t.title, t.title_override) for t in tabs] == [
        ("🟤 dotfiles", False),
        ("💠 mac work", True),
    ]
    lines = "\n".join(snapshot.describe_snapshot(data))
    assert '"🟤 dotfiles"' in lines and '"💠 mac work"  [tab override]' in lines


def test_old_snapshot_tabs_without_titles_still_load_and_plan_pane_names(
    tmp_path: Path,
) -> None:
    pane = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), title="notes")
    doc = _snapshot_of(pane)
    assert "title" not in doc["windows"][0]["tabs"][0]  # serialisation unchanged
    action = snapshot.plan_actions(snapshot.build_plan(doc, set(), _NO_BLOCKERS, []))[0]
    assert (action.tab_title, action.title) == ("", "notes")


def test_plan_puts_the_tab_title_on_the_first_pane_only(tmp_path: Path) -> None:
    left = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), title="l")
    right = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), title="r")
    tab = snapshot.SnapTab(
        snapshot.SnapNode("vertical", [left, right]), title="T", title_override=True
    )
    doc = snapshot.windows_to_json([snapshot.SnapWindow(tabs=[tab])], "2026-10-27T10:10:35+01:00")
    plan = snapshot.build_plan(doc, set(), _NO_BLOCKERS, [])
    first, second = snapshot.plan_actions(plan)
    assert (first.tab_title, first.tab_title_override, second.tab_title) == ("T", True, "")
    assert '"T"  [tab override]' in "\n".join(snapshot.describe_plan(plan))


def test_deliver_collects_per_pane_failures_without_aborting() -> None:
    log: list[str] = []
    broken = FakeSession("broken", log, fail_send=True)
    good = FakeSession("good", log)
    actions = [
        snapshot.PaneAction(command="cd /a", kind="shell", cwd="/a"),
        snapshot.PaneAction(command="cd /b", kind="shell", cwd="/b"),
    ]
    failures = asyncio.run(snapshot._deliver([(actions[0], broken), (actions[1], good)]))
    assert len(failures) == 1 and "/a" in failures[0]
    assert good.sent == ["cd /b\n"]  # the later pane still got its command


class SettlingSession(FakeSession):
    """A pane whose ``jobName`` walks a scripted startup: login → rc children → shell."""

    def __init__(self, name: str, log: list[str], jobs: list[str]) -> None:
        super().__init__(name, log)
        self.jobs = list(jobs)
        self.polls: list[str] = []

    async def async_get_variable(self, name: str) -> str:
        job = self.jobs.pop(0) if len(self.jobs) > 1 else self.jobs[0]
        self.polls.append(job)
        return job


@pytest.fixture(autouse=True)
def _fast_shell_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "_SHELL_POLL_SECONDS", 0.0)
    monkeypatch.setattr(snapshot, "_TITLE_WAIT_TIMEOUT", 0.0)


def test_is_shell_job_recognises_login_shells_and_paths() -> None:
    assert snapshot.is_shell_job("zsh") and snapshot.is_shell_job("-zsh")
    assert snapshot.is_shell_job("/bin/bash") and snapshot.is_shell_job("fish")
    assert not snapshot.is_shell_job("login") and not snapshot.is_shell_job("python3.14")
    assert not snapshot.is_shell_job("") and not snapshot.is_shell_job(None)


def test_await_shell_waits_for_the_shell_to_stay_idle_across_polls() -> None:
    log: list[str] = []
    pane = SettlingSession("p", log, ["login", "zsh", "starship", "zsh", "lsd", "zsh"])
    assert asyncio.run(snapshot._await_shell(pane)) is True
    # a lone "zsh" between two startup children never counts: 3 consecutive polls needed
    assert pane.polls == ["login", "zsh", "starship", "zsh", "lsd", "zsh", "zsh", "zsh"]


def test_await_shell_gives_up_after_the_timeout_and_reports_it() -> None:
    log: list[str] = []
    stuck = SettlingSession("p", log, ["python3"])
    assert asyncio.run(snapshot._await_shell(stuck, timeout=0.0)) is False


def test_await_shell_types_anyway_when_the_pane_has_no_variables() -> None:
    class Mute:
        async def async_get_variable(self, name: str) -> str:
            raise RuntimeError("no such variable")

    assert asyncio.run(snapshot._await_shell(Mute())) is False


def test_deliver_waits_for_every_pane_before_typing() -> None:
    log: list[str] = []
    slow = SettlingSession("slow", log, ["login", "obsidian_settings.sh", "zsh"])
    fast = SettlingSession("fast", log, ["zsh"])
    actions = [
        snapshot.PaneAction(command="cd /slow", kind="shell", cwd="/slow"),
        snapshot.PaneAction(command="cd /fast", kind="shell", cwd="/fast"),
    ]
    failures = asyncio.run(snapshot._deliver([(actions[0], slow), (actions[1], fast)]))
    assert failures == []
    assert slow.polls[:3] == ["login", "obsidian_settings.sh", "zsh"]  # waited through startup
    assert slow.sent == ["cd /slow\n"] and fast.sent == ["cd /fast\n"]


# --------------------------------------------------------------------------- #
# Phase 1 against fake iTerm windows/tabs (the just-created-object gotcha)
# --------------------------------------------------------------------------- #
class FakeTab:
    """A tab exactly as the Python API hands it back right after creation.

    ``current_session`` is ``None`` — ``active_session_id`` only arrives with a later
    layout notification — while ``sessions`` already lists the one real session.
    """

    def __init__(self, session: FakeSession | None) -> None:
        self.sessions = [session] if session else []
        self.current_session = None
        self.selected = False

    async def async_select(self) -> None:
        self.selected = True


class FakeWindow:
    """A fresh window: ``current_tab`` is ``None`` too (``selected_tab_id`` unset)."""

    def __init__(self, log: list[str], sessions: list[FakeSession | None]) -> None:
        self.log = log
        self.tabs = [FakeTab(sessions[0])]
        self.current_tab = None
        self._pending = list(sessions[1:])
        self.frame: object = None

    async def async_create_tab(self) -> FakeTab:
        self.log.append("create_tab")
        tab = FakeTab(self._pending.pop(0))
        self.tabs.append(tab)
        return tab

    async def async_set_frame(self, frame: object) -> None:
        self.frame = frame


def _fake_iterm(monkeypatch: pytest.MonkeyPatch, log: list[str], *windows: FakeWindow) -> None:
    """Route ``iterm2.Window.async_create`` / ``async_get_app`` to the fakes, logging both."""
    import iterm2

    queue = list(windows)

    async def create(connection: object) -> FakeWindow:
        del connection
        log.append("create_window")
        return queue.pop(0)

    async def get_app(connection: object) -> object:
        del connection
        log.append("get_app")
        return object()

    monkeypatch.setattr(iterm2.Window, "async_create", staticmethod(create))
    monkeypatch.setattr(iterm2, "async_get_app", get_app)


def test_build_window_addresses_fresh_tabs_through_sessions_not_current_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: every pane of a restore was skipped because ``current_tab`` and
    ``current_session`` are ``None`` on objects the API has just created."""
    log: list[str] = []
    first, second = FakeSession("t0", log), FakeSession("t1", log)
    window = FakeWindow(log, [first, second])
    _fake_iterm(monkeypatch, log, window)
    plan = snapshot.WindowPlan(
        tabs=[
            snapshot.TabPlan(_leaf("a")),
            snapshot.TabPlan(snapshot.PlanNode("horizontal", [_leaf("b"), _leaf("c")])),
        ]
    )
    built, leaves, lost = asyncio.run(snapshot._build_window(object(), plan))
    assert built is window and lost == []
    assert [a.title for a, _ in leaves] == ["a", "b", "c"]
    assert [s.name for _, s in leaves] == ["t0", "t1", "t1.h1"]
    assert log == ["create_window", "create_tab", "t1 -H-> t1.h1"]


def test_build_window_reports_a_sessionless_tab_per_pane_and_keeps_going(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []
    window = FakeWindow(log, [FakeSession("t0", log), None, FakeSession("t2", log)])
    _fake_iterm(monkeypatch, log, window)
    live = snapshot.PaneAction(command=None, kind="claude", cwd="/live", skipped=True)
    plan = snapshot.WindowPlan(
        tabs=[
            snapshot.TabPlan(_leaf("a")),
            snapshot.TabPlan(snapshot.PlanNode("vertical", [_leaf("b"), live, _leaf("c")])),
            snapshot.TabPlan(_leaf("d")),
        ]
    )
    _, leaves, lost = asyncio.run(snapshot._build_window(object(), plan))
    assert [a.title for a, _ in leaves] == ["a", "d"]  # the later tab is still built
    assert len(lost) == 2 and all("no session for tab 2" in text for text in lost)
    assert all(text.startswith("shell pane in /x") for text in lost)  # skipped pane not counted


def test_sole_session_falls_back_to_current_session_only_for_odd_tabs() -> None:
    class Odd:
        sessions = ["s1", "s2"]
        current_session = "s2"

    class Fresh:
        sessions = ["only"]
        current_session = None

    class Empty:
        sessions: list[object] = []
        current_session = None

    assert snapshot._sole_session(Fresh()) == "only"
    assert snapshot._sole_session(Odd()) == "s2"
    assert snapshot._sole_session(Empty()) is None
    assert snapshot._sole_session(None) is None


def test_execute_plan_installs_the_app_delegate_then_delivers_every_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``-y`` skips the guard (the only other ``async_get_app`` caller) — the executor must
    install the delegate itself or ``async_create_tab`` asserts; and every planned pane
    of every window gets its command."""
    log: list[str] = []
    w1 = FakeWindow(log, [FakeSession("w1t0", log), FakeSession("w1t1", log)])
    w2 = FakeWindow(log, [FakeSession("w2t0", log)])
    _fake_iterm(monkeypatch, log, w1, w2)
    plan = [
        snapshot.WindowPlan(
            selected_tab=1, tabs=[snapshot.TabPlan(_leaf("a")), snapshot.TabPlan(_leaf("b"))]
        ),
        snapshot.WindowPlan(tabs=[snapshot.TabPlan(_leaf("c"))]),
    ]
    failures = asyncio.run(snapshot.execute_plan(object(), plan))
    assert failures == []
    assert log[:2] == ["get_app", "create_window"]  # delegate first, tabs after
    typed = [t.sessions[0].sent for w in (w1, w2) for t in w.tabs]
    assert typed == [["echo a\n"], ["echo b\n"], ["echo c\n"]]
    assert w1.tabs[1].selected and not w1.tabs[0].selected
    assert snapshot.report_restore(snapshot.plan_actions(plan), failures) == 0


def test_execute_plan_counts_lost_panes_as_failures_in_the_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log: list[str] = []
    window = FakeWindow(log, [FakeSession("t0", log), None])
    _fake_iterm(monkeypatch, log, window)
    plan = [snapshot.WindowPlan(tabs=[snapshot.TabPlan(_leaf("a")), snapshot.TabPlan(_leaf("b"))])]
    failures = asyncio.run(snapshot.execute_plan(object(), plan))
    assert len(failures) == 1 and failures[0].startswith("window 1: shell pane in /x")
    assert snapshot.report_restore(snapshot.plan_actions(plan), failures) == 1
    assert "restored 1 pane(s), skipped 0, failed 1" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Guards + exit-code aggregation
# --------------------------------------------------------------------------- #
def test_other_pane_count_excludes_the_pane_running_the_command() -> None:
    raw = [
        _window({"pane": _pane("AAAA", "/dev/ttys000", None)}),
        _window(
            {
                "split": "vertical",
                "children": [
                    {"pane": _pane("BBBB", "/dev/ttys001", None)},
                    {"pane": _pane("CCCC", "/dev/ttys002", None)},
                ],
            }
        ),
    ]
    assert snapshot.other_pane_count(raw, "w0t0p0:aaaa") == 2  # case-insensitive uuid tail
    assert snapshot.other_pane_count(raw, "") == 3  # unknown own pane -> count them all
    assert snapshot.other_pane_count([], "w0t0p0:aaaa") == 0


def test_report_restore_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    clean = [
        snapshot.PaneAction(command="cd /a", kind="shell"),
        snapshot.PaneAction(command=None, skipped=True, kind="claude"),
    ]
    assert snapshot.report_restore(clean, []) == 0
    assert "restored 1 pane(s), skipped 1, failed 0" in capsys.readouterr().out

    errored = [*clean, snapshot.PaneAction(command="cd /b", error=True, note="boom", cwd="/b")]
    assert snapshot.report_restore(errored, []) == 1
    assert "boom" in capsys.readouterr().err

    assert snapshot.report_restore(clean, ["window 1: nope"]) == 1
    assert "window 1: nope" in capsys.readouterr().err


def test_restore_commands_falls_back_to_the_shipped_default() -> None:
    from command_center.config import Config

    assert "vim" in snapshot.restore_commands(Config())
    assert snapshot.restore_commands(Config(snapshot_restore_commands=[])) == list(
        snapshot.DEFAULT_RESTORE_COMMANDS
    )
    assert snapshot.restore_commands(Config(snapshot_restore_commands=["htop", " "])) == ["htop"]


def test_snapshot_restore_commands_is_a_real_config_key() -> None:
    from command_center.config import DEFAULTS, Config

    assert DEFAULTS["snapshot_restore_commands"] == Config().snapshot_restore_commands


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #
def test_both_commands_refuse_under_the_tmux_launcher(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from command_center import config as config_module

    real = config_module.load_config

    def _tmux() -> object:
        cfg = real()
        cfg.launcher = "tmux"
        return cfg

    monkeypatch.setattr(config_module, "load_config", _tmux)
    assert snapshot.run_snapshot(argparse.Namespace(list=False, dry_run=False)) == 1
    assert "iTerm2-only" in capsys.readouterr().err
    args = argparse.Namespace(name=None, dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 1
    assert "iTerm2-only" in capsys.readouterr().err


def test_snapshot_list_reports_counts_and_age(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    path = snapshot.write_snapshot(_doc())
    assert snapshot.run_snapshot(argparse.Namespace(list=True, dry_run=False)) == 0
    out = capsys.readouterr().out
    assert path.name in out and "1 window(s), 1 tab(s), 1 pane(s), 0 claude" in out


def test_snapshot_list_is_empty_before_the_first_capture(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    assert snapshot.run_snapshot(argparse.Namespace(list=True, dry_run=False)) == 0
    assert "no snapshots yet" in capsys.readouterr().out


def test_restore_reports_a_missing_snapshot(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    args = argparse.Namespace(name="does-not-exist", dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 1
    assert "no snapshot does-not-exist" in capsys.readouterr().err


def test_restore_dry_run_prints_the_plan_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("--dry-run must never open an iTerm2 connection")

    monkeypatch.setattr(snapshot, "_connect", _boom)
    pane = snapshot.SnapPane(kind="shell", cwd=str(tmp_path), title="notes")
    path = snapshot.write_snapshot(_snapshot_of(pane))
    args = argparse.Namespace(name=path.name, dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 0
    out = capsys.readouterr().out
    assert f"restoring {path.name}" in out and "ago" in out
    assert f"+ cd {tmp_path}" in out


def test_restore_dry_run_exits_1_when_a_pane_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from command_center import core

    monkeypatch.setattr(core, "resume_blockers", lambda _s, _c, _d: ["nothing to resume"])
    pane = snapshot.SnapPane(kind="claude", cwd=str(tmp_path), session_id="dead")
    path = snapshot.write_snapshot(_snapshot_of(pane))
    args = argparse.Namespace(name=path.name, dry_run=True, yes=False)
    assert snapshot.run_restore(args) == 1
    assert "nothing to resume" in capsys.readouterr().out


def test_cli_registers_both_subcommands() -> None:
    from command_center import cli

    parser = cli.build_parser()
    args = parser.parse_args(["snapshot", "-n"])
    assert args.func is cli.cmd_snapshot and args.dry_run is True
    args = parser.parse_args(["restore-snapshot", "20260830-101112", "-y"])
    assert args.func is cli.cmd_restore_snapshot
    assert (args.name, args.yes, args.dry_run) == ("20260830-101112", True, False)


# --------------------------------------------------------------------------- #
# core.resume_blockers — the shared resume pre-flight
# --------------------------------------------------------------------------- #
def test_resume_blockers_is_clean_for_a_session_with_a_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import core

    home = tmp_path / "claude-home"
    project = home / "projects" / "-repo-app"
    project.mkdir(parents=True)
    (project / "sess-x.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    assert not core.resume_blockers("sess-x", "/repo/app", str(home))


def test_resume_blockers_flags_a_missing_transcript() -> None:
    from command_center import core

    blockers = core.resume_blockers("ghost", "/repo/app", "")
    assert len(blockers) == 1 and "no recorded conversation" in blockers[0]
    assert not blockers[0].startswith("error:")  # the caller adds the prefix


def test_cmd_resume_still_reports_the_blocker_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refactor onto core.resume_blockers must not change `ccc resume`'s stderr."""
    import argparse

    from command_center.cli import cmd_resume
    from command_center.store import Store

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    with Store(tmp_path / "command-center" / "state.db") as store:
        store.ensure("dead-sess", cwd="/repo")
    monkeypatch.setattr(os, "execvp", lambda *_a: pytest.fail("must not exec"))
    assert cmd_resume(argparse.Namespace(session_id="dead-sess")) == 1
    assert "error: no recorded conversation for dead-sess" in capsys.readouterr().err


def test_launcher_path_snapshots_sessions_and_reopens_them_through_the_launcher(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-iTerm launcher (tp#3467 B9) saves the live Claude session list, geometry-free,
    and restores each session not already live through the launcher on its own account;
    a blocked one is an error, an iTerm snapshot's non-Claude pane is skipped."""
    repo = str(tmp_path)
    live = [
        _live("sess-b", 2, repo, "/acct/work"),
        _live("sess-a", 1, repo),
        LiveSession(pid=3, session_id="sess-h", cwd=repo, alive=True, entrypoint="sdk-cli"),
    ]
    live[0].started_at, live[1].started_at = 2, 1
    store = {"sess-a": snapshot.StoreRow("sess-a", config_dir="/acct/me", no_codex=True)}
    data = snapshot.build_session_snapshot(live, store, created_at="2026-12-19T10:00:00+01:00")
    assert data["layout"] == snapshot.LAYOUT_SESSIONS and data["windows"][0]["frame"] is None
    panes = _panes(data)
    assert [(p.session_id, p.config_dir, p.no_codex) for p in panes] == [
        ("sess-a", "/acct/me", True),
        ("sess-b", "/acct/work", False),
    ]
    data["windows"].append(_window({"pane": {"kind": "shell", "cwd": repo}}))
    blocked = {"sess-b": ["no recorded conversation"]}
    pairs = snapshot.plan_launcher_restore(
        data, {"sess-live"}, lambda sid, *_a: blocked.get(sid, [])
    )
    opened: list[str] = []

    def _open(pane: snapshot.SnapPane) -> bool:
        opened.append(pane.session_id)
        return True

    rc = snapshot.restore_through_launcher(pairs, dry_run=False, opener=_open)
    assert opened == ["sess-a"]
    assert rc == 1  # sess-b is blocked
    out = capsys.readouterr().out
    assert "window geometry is not restored" in out
    assert "restored 1 pane(s), skipped 1, failed 1" in out


def test_launcher_restore_skips_live_sessions_and_flags_a_tab_that_did_not_open(
    tmp_path: Path,
) -> None:
    """A live session is never reopened (no duplicate), a launcher refusal is an error."""
    data = snapshot.build_session_snapshot(
        [_live("sess-live", 1, str(tmp_path)), _live("sess-gone", 2, str(tmp_path))], {}
    )
    pairs = snapshot.plan_launcher_restore(data, {"sess-live"}, lambda *_a: [])
    actions = snapshot.execute_launcher_restore(pairs, opener=lambda _pane: False)
    assert [(a.skipped, a.error) for a in actions] == [(False, True), (True, False)]  # by id
    assert actions[0].note == "the launcher opened no tab"
    assert any("resume sess-gon" in line for line in snapshot.describe_launcher_plan(pairs))
