"""Repo moves through an installed code-root resolver: grouping, launch cwd, locks, quiesce.

The stored cwd and transcript paths never change; every launch resolves the directory
it runs in at the call site, and a paused, fenced or ambiguous repo holds the start.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest
from coderootstub import Layout, fence, install, set_state
from storestub import _TTL, _store

from command_center import (
    colors,
    config,
    repo_quiesce,
    repo_resolver,
    repos,
    resume,
    terminal,
)
from command_center.models import LiveSession
from command_center.store import Store
from command_center.views.tui import CommandCenterApp


@pytest.fixture(name="layout")
def _layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    return install(tmp_path, monkeypatch)


def test_no_resolver_keeps_the_tree_behaviour(tmp_path: Path) -> None:
    """Without an installed resolver nothing maps and every cwd launches as stored."""
    assert repo_resolver.registry() is None
    assert repos.category_of(str(tmp_path / "x"), "") is None
    assert repos.launch_cwd(str(tmp_path / "x")) == str(tmp_path / "x")


def test_dashboard_groups_a_moved_repo_as_before(layout: Layout) -> None:
    """Both spellings group identically, before and after the move (the dashboard view)."""
    root = repos.repo_root()
    before = [colors.folder_split(str(layout.old("alpha", "sub")), root)]
    set_state(layout, "alpha", "moved")
    after = [
        colors.folder_split(str(layout.old("alpha", "sub")), root),
        colors.folder_split(str(layout.new("alpha", "sub")), root),
    ]
    assert before + after == [("llms", "alpha/sub")] * 3
    assert colors.short_folder(str(layout.new("alpha")), root) == "llms/alpha"
    assert repos.repo_id(str(layout.new("alpha", "x.py"))) == "alpha"


def test_picker_lists_a_moved_repo_at_its_new_checkout(layout: Layout) -> None:
    """A repo gone from the tree stays in the future-job picker, at its code-root dir."""
    set_state(layout, "alpha", "moved")
    layout.old("alpha").rmdir()
    assert "llms" in repos.categories()
    assert repos.repos_in("llms") == ["alpha"]
    assert repos.repo_path("llms", "alpha") == layout.new("alpha")


def test_old_future_job_launches_in_the_new_checkout(layout: Layout) -> None:
    """An old job's stored tree cwd (a sub-dir, an in-checkout worktree) maps to the move."""
    old = str(layout.old("alpha", ".worktrees.noindex", "w1"))
    assert repos.launch_cwd(old) == old  # still legacy: unchanged
    set_state(layout, "alpha", "moved")
    assert repos.launch_cwd(old) == str(layout.new("alpha", ".worktrees.noindex", "w1"))
    assert repos.launch_cwd(str(layout.new("alpha"))) == str(layout.new("alpha"))


def test_new_repo_goes_to_the_code_root_once_repos_moved(layout: Layout) -> None:
    """A repo created on a moved host got a path below the abandoned tree."""
    cfg = config.Config(new_repo_owner="example.org/team")
    assert repos.parse_repo_path("llms fresh", cfg) == layout.legacy / "llms" / "fresh"  # a tree
    set_state(layout, "alpha", "moved")
    assert repos.parse_repo_path("llms fresh -p", cfg) == layout.new("fresh")
    # Existing repos stay where they are: moved, still in the tree, in the tree but unlisted.
    (layout.legacy / "llms" / "unlisted").mkdir()
    assert repos.parse_repo_path("llms alpha", cfg) == layout.new("alpha")
    assert repos.parse_repo_path("infra beta", cfg) == layout.old("beta")
    assert repos.parse_repo_path("llms unlisted", cfg) == layout.legacy / "llms" / "unlisted"


@pytest.mark.parametrize(
    ("owner", "name", "missing"),
    [
        ("", "fresh", "set new_repo_owner"),
        ("example.org", "fresh", "<host>/<owner>"),
        ("example.org/..", "fresh", "<host>/<owner>"),
        ("example.org/team", "a/b", "not a repo name"),
    ],
)
def test_new_repo_without_a_known_place_is_refused_and_not_created(
    layout: Layout, owner: str, name: str, missing: str
) -> None:
    """The TUI names what is missing and neither runs the create command nor opens a job."""
    set_state(layout, "alpha", "moved")
    said: list[str] = []
    app = SimpleNamespace(
        cfg=config.Config(new_repo_owner=owner),
        notify=lambda text, **_kw: said.append(text),
        push_screen=lambda _screen, done: done(f"llms {name}"),
        _spawn_repo_create=lambda *_a: pytest.fail("created"),
        _open_new_job_dialog=lambda *_a: pytest.fail("job dialog opened"),
    )
    CommandCenterApp._new_repo_then_job(app, "llms")  # type: ignore[arg-type]
    assert len(said) == 1 and missing in said[0]


def test_tui_starts_a_job_whose_repo_moved(layout: Layout, tmp_path: Path) -> None:
    """The TUI checked the stored folder and refused a moved repo with "Repo not found"."""
    said: list[str] = []
    opened: list[tuple[str, str]] = []
    with _store(tmp_path) as store:
        store.create_draft("job", str(layout.old("alpha")), "aim")
        app = SimpleNamespace(
            store=store,
            notify=lambda text, **_kw: said.append(text),
            _open_job_tab=lambda sid, cwd: opened.append((sid, cwd)),
        )
        set_state(layout, "alpha", "moved")
        layout.old("alpha").rmdir()
        CommandCenterApp._start_job(app, "job")  # type: ignore[arg-type]
        assert (said, opened) == ([], [("job", str(layout.new("alpha")))])
        repos.set_paused("alpha", True)
        CommandCenterApp._start_job(app, "job")  # type: ignore[arg-type]
        assert len(opened) == 1 and "paused" in said[0]


@pytest.mark.parametrize("hold", ["ambiguous", "fenced", "paused"])
def test_held_repo_refuses_the_resume_and_keeps_its_transcript(
    layout: Layout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str
) -> None:
    """A held resume opens nothing; the row's cwd and the transcript bytes stay as they were."""
    if hold == "ambiguous":
        set_state(layout, "alpha", "bogus")
    elif hold == "fenced":
        fence(layout, "alpha")
    else:
        repos.set_paused("alpha", True)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b'{"type":"user"}\n')
    with Store() as store:
        store.ensure("s1", cwd=str(layout.old("alpha")))
    monkeypatch.setattr(terminal, "_open_tab", lambda *a, **k: pytest.fail("a tab opened"))
    with pytest.raises(repo_resolver.RepoHeld) as held:
        repos.launch_cwd(str(layout.old("alpha")))
    assert held.value.kind == hold
    assert not terminal.resume_in_new_tab(str(layout.old("alpha")), "s1")
    assert terminal.start_job_launch("s1") == ""
    with Store() as store:
        row = store.get("s1")
    assert row is not None and row.cwd == str(layout.old("alpha"))
    assert transcript.read_bytes() == b'{"type":"user"}\n'


def test_paused_repo_refuses_a_start_while_another_starts(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc quiesce`` pauses one repo id; a start in the other repo still opens its tab."""
    opened: list[str] = []

    def fake_open(cmd: str, **_kw: object) -> str:
        opened.append(cmd)
        return "iterm"

    monkeypatch.setattr(terminal, "_open_tab", fake_open)
    monkeypatch.setattr(
        terminal, "resolve_backend", lambda **_k: terminal.pinned_backend(terminal.BACKEND_ITERM)
    )
    with Store() as store:
        for sid, repo in (("ja", "alpha"), ("jb", "beta")):
            store.ensure(sid, cwd=str(layout.old(repo)))
            store.update_fields(sid, draft=True)
    assert repos.set_paused("alpha", True)
    assert repos.paused_repos() == ["alpha"]
    assert terminal.start_job_launch("ja") == ""
    assert terminal.start_job_launch("jb") == "iterm"
    assert len(opened) == 1 and "jb" in opened[0]
    queue = resume.QueueState(entries={"ja": resume.Entry("ja", "", str(layout.old("alpha")))})
    assert resume._repo_held(queue.entries["ja"].cwd)
    assert repos.set_paused("alpha", False)
    assert terminal.start_job_launch("ja") == "iterm"


def test_lock_contends_through_both_path_spellings(layout: Layout, tmp_path: Path) -> None:
    """The same file reached through the tree path and the code-root path is one lock."""
    set_state(layout, "alpha", "moved")
    old, new = str(layout.old("alpha", "a.py")), str(layout.new("alpha", "a.py"))
    store = _store(tmp_path)
    for sid in ("A", "B"):
        store.ensure(sid, cwd=str(layout.new("alpha")))
    live = {"A", "B"}
    assert store.acquire_file_lock("A", old, 1000, live, _TTL) is None
    assert store.acquire_file_lock("B", new, 1001, live, _TTL) == "A"
    assert store.release_file_lock("A", new)  # released under the other spelling
    assert store.acquire_file_lock("B", new, 1002, live, _TTL) is None
    assert store.acquire_file_lock("A", old, 1003, live, _TTL) == "B"
    store.close()


class _Adapter:
    def __init__(self, live: list[LiveSession]) -> None:
        self.live = live

    def discover(self) -> list[LiveSession]:
        return self.live


def test_foreign_cwd_lock_blocks_the_quiesce(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A session working in beta that holds a lock on an alpha file keeps alpha busy."""
    live = [LiveSession(pid=7, session_id="B", cwd=str(layout.old("beta")), alive=True)]
    with Store() as store:
        store.ensure("B", cwd=str(layout.old("beta")))
        assert (
            store.acquire_file_lock("B", str(layout.old("alpha", "a.py")), 1, {"B"}, _TTL) is None
        )
        holders = repo_quiesce.collect("alpha", _Adapter(live), store, resume.QueueState(), 2)
    assert holders.busy() and not holders.sessions
    assert holders.locks[0]["foreign"] and holders.locks[0]["session_id"] == "B"
    monkeypatch.setattr("command_center.adapters.ClaudeAdapter", lambda: _Adapter(live))
    monkeypatch.setattr("command_center.models.now_ms", lambda: 2)
    args = argparse.Namespace(repo="alpha-alias", list=False, release=False, json=False)
    assert repo_quiesce.cmd_quiesce(args) == repo_quiesce.EXIT_HELD
    assert repos.is_paused("alpha") and "lock" in capsys.readouterr().out
    args.release = True
    assert repo_quiesce.cmd_quiesce(args) == repo_quiesce.EXIT_QUIET
    assert not repos.is_paused("alpha")
