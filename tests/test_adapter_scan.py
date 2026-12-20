"""Claude adapter.

The headless transcript probe, event pairing, pending background work and human prompts.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path

import pytest
from adapterstub import _assistant_rec, _bg_bash_use, _codex_marker_line, _rec, _write_session

from command_center.adapters import ClaudeAdapter
from command_center.adapters.claude import events_in_file, pending_background_work


def _adapter_with(tmp_path: Path, name: str, text: str) -> tuple[ClaudeAdapter, Path]:
    """A ClaudeAdapter over *tmp_path* plus a written ``/repo`` transcript for *name*."""
    proj = tmp_path / "projects" / "-repo"
    proj.mkdir(parents=True, exist_ok=True)
    path = proj / f"{name}.jsonl"
    path.write_text(text, encoding="utf-8")
    return ClaudeAdapter(claude_home=tmp_path), path


def test_scan_transcript_headless_is_probed_once_and_carried_on_a_grow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The headless fact is persisted, not re-probed: an unchanged file with the fact
    already known costs one stat, and a same-path GROW carries it forward (an append-only
    file's first record cannot change)."""
    from command_center.adapters import claude as claude_mod

    adapter, path = _adapter_with(tmp_path, "sid", _rec(type="queue-operation") + "\n")

    first = adapter.scan_transcript("/repo", "sid", None)
    assert first is not None and first.headless is True

    # Known fact + untouched file → the SAME object (nothing to re-persist).
    assert adapter.scan_transcript("/repo", "sid", first) is first

    # A prior row from before the column existed (headless None) on an UNCHANGED file:
    # the probe runs once and a NEW object comes back so the caller persists it.
    legacy = dataclasses.replace(first, headless=None)
    filled = adapter.scan_transcript("/repo", "sid", legacy)
    assert filled is not None and filled is not legacy and filled.headless is True
    assert (filled.path, filled.mtime_ns, filled.size) == (
        legacy.path,
        legacy.mtime_ns,
        legacy.size,
    )

    # A GROW on the same path carries the fact forward without opening the first record.
    def _boom(*_args: object, **_kwargs: object) -> bool | None:
        raise AssertionError("a same-path grow must not re-probe the first record")

    monkeypatch.setattr(claude_mod, "first_record_is_queue_op", _boom)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_assistant_rec("claude-fable-5") + "\n")
    grown = adapter.scan_transcript("/repo", "sid", first)
    assert grown is not None and grown is not first and grown.headless is True


def _padded(record: str, size: int) -> str:
    """*record* as the first line of a transcript, space-padded to exactly *size* bytes.

    Lets a test rewrite a transcript at a CHOSEN byte size (the identity `scan_transcript`
    pins) with a different first record.
    """
    line = record + "\n"
    assert len(line) <= size
    return line + " " * (size - len(line))


def test_scan_transcript_headless_is_reprobed_on_any_other_identity_change(
    tmp_path: Path,
) -> None:
    """A same-size rewrite and a truncation are not appends, so the first record CAN have
    changed — both re-probe rather than carry the stale fact."""
    adapter, path = _adapter_with(tmp_path, "sid", _padded(_rec(type="queue-operation"), 200))
    first = adapter.scan_transcript("/repo", "sid", None)
    assert first is not None and first.headless is True and first.size == 200

    # (a) same-size rewrite (different mtime): re-probed, so the fact FLIPS.
    path.write_text(_padded(_rec(type="last-prompt"), 200), encoding="utf-8")
    bump = first.mtime_ns + 1_000_000_000
    os.utime(path, ns=(bump, bump))
    rewritten = adapter.scan_transcript("/repo", "sid", first)
    assert rewritten is not None and rewritten.size == first.size  # same identity size
    assert rewritten.headless is False

    # (b) truncation / replacement: strictly smaller → re-probed, flips back.
    path.write_text(_padded(_rec(type="queue-operation"), 100), encoding="utf-8")
    smaller = adapter.scan_transcript("/repo", "sid", rewritten)
    assert smaller is not None and smaller.size < rewritten.size
    assert smaller.headless is True


def test_scan_transcript_undetermined_headless_writes_nothing(tmp_path: Path) -> None:
    """An empty / mid-write transcript learns nothing, so the prior row comes back
    UNCHANGED (identity) — otherwise every pass would rewrite that row forever."""
    adapter, path = _adapter_with(tmp_path, "sid", "")

    first = adapter.scan_transcript("/repo", "sid", None)
    assert first is not None and first.headless is None  # empty file → undetermined

    # Same object back: nothing was learned this pass, so nothing is persisted.
    assert adapter.scan_transcript("/repo", "sid", first) is first

    # Appended for real → the fact finally lands.
    path.write_text(_rec(type="queue-operation") + "\n", encoding="utf-8")
    second = adapter.scan_transcript("/repo", "sid", first)
    assert second is not None and second.headless is True

    # A malformed first record is the same kind of "not yet": None, then the real value
    # once the line is complete.
    _, broken = _adapter_with(tmp_path, "broken", '{"type": "queue-oper')
    partial = adapter.scan_transcript("/repo", "broken", None)
    assert partial is not None and partial.headless is None
    broken.write_text(_rec(type="queue-operation") + "\n", encoding="utf-8")
    repaired = adapter.scan_transcript("/repo", "broken", partial)
    assert repaired is not None and repaired.headless is True


def test_scan_transcript_clamps_the_scanned_offset_to_the_pinned_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Property P: ``codex_scanned_to <= size`` in every persisted row.

    ``codex_marker_in_file`` reports the size IT saw at its own open, which on a live
    transcript can exceed the ``stat()`` taken a moment earlier. An unclamped offset
    would then let a later SAME-SIZE rewrite resume past bytes that were never scanned
    and miss the marker in them.
    """
    from command_center.adapters import claude as claude_mod

    body = "x" * 99 + "\n"
    adapter, path = _adapter_with(tmp_path, "sid", body)
    assert path.stat().st_size == 100

    monkeypatch.setattr(claude_mod, "codex_marker_in_file", lambda *_a, **_k: (False, 200))
    row = adapter.scan_transcript("/repo", "sid", None)
    assert row is not None and row.size == 100
    assert row.codex_scanned_to == 100  # clamped to the size THIS row pins

    # Now the file really is 200 bytes with the marker at byte 120 — past the clamped
    # offset, so the real scan resumes from 100 and still finds it. Had the row kept the
    # unclamped 200 it would have resumed at 200 and missed the marker entirely.
    monkeypatch.undo()
    marker = claude_mod._CODEX_WORKFLOW_MARKER
    tail = 199 - 120 - len(marker)
    assert tail >= 0
    path.write_text("y" * 120 + marker + "z" * tail + "\n", encoding="utf-8")
    assert path.stat().st_size == 200
    os.utime(path, ns=(row.mtime_ns + 1_000_000_000, row.mtime_ns + 1_000_000_000))
    second = adapter.scan_transcript("/repo", "sid", row)
    assert second is not None and second.codex is True


def test_scan_transcript_survives_a_stale_concurrent_writer(tmp_path: Path) -> None:
    """Property P: whichever of two scanners persisted last, the next pass re-derives
    every fact from the CURRENT file — a stale row costs one bounded re-read, never a
    wrong answer (the store deliberately carries no ordering guard)."""
    adapter, path = _adapter_with(tmp_path, "sid", _assistant_rec("claude-opus-4-8") + "\n")
    scan_a = adapter.scan_transcript("/repo", "sid", None)  # v1: no marker
    assert scan_a is not None and scan_a.codex is False

    with path.open("a", encoding="utf-8") as handle:
        handle.write(_codex_marker_line())
        handle.write(_assistant_rec("claude-fable-5") + "\n")
    scan_b = adapter.scan_transcript("/repo", "sid", scan_a)
    assert scan_b is not None and scan_b.codex is True

    # A peer re-persisted the STALE v1 row; this pass starts from it again and still lands
    # on the truth (marker found, model from the tail).
    again = adapter.scan_transcript("/repo", "sid", scan_a)
    assert again is not None and again.codex is True
    assert again.model == "claude-fable-5"
    assert again.codex_scanned_to <= again.size  # the invariant holds on every row


def test_scan_transcript_reuses_the_prior_row_when_nothing_changed(tmp_path: Path) -> None:
    """An unchanged transcript costs one stat() and hands back the SAME object — the
    identity callers use to know there is nothing to re-persist."""
    adapter = ClaudeAdapter(claude_home=tmp_path)
    proj = tmp_path / "projects" / "-repo"
    proj.mkdir(parents=True)
    path = proj / "sid.jsonl"
    path.write_text(_assistant_rec("claude-opus-4-8") + "\n", encoding="utf-8")

    first = adapter.scan_transcript("/repo", "sid", None)
    assert first is not None
    assert first.session_id == "sid" and first.path == str(path)
    assert first.model == "claude-opus-4-8" and first.codex is False
    assert first.size == path.stat().st_size and first.codex_scanned_to == first.size
    assert first.scanned_at > 0

    assert adapter.scan_transcript("/repo", "sid", first) is first  # identity, not equality

    # An appended turn on a NEW model → a fresh row (bigger, re-read).
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_assistant_rec("claude-fable-5") + "\n")
    second = adapter.scan_transcript("/repo", "sid", first)
    assert second is not None and second is not first
    assert second.model == "claude-fable-5" and second.size > first.size

    assert adapter.scan_transcript("/repo", "missing", None) is None  # no transcript


def test_scan_transcript_trusts_the_stored_path_before_resolving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (tp#3541): every row of ``ccc ls`` re-resolved its transcript (cwd
    realpath, own-folder probes, and for a transcript outside its cwd's folder a sweep of
    every project folder). A prior scan's path that still exists under ``projects/`` is
    used as is; a gone or foreign one goes through the full resolution."""
    adapter = ClaudeAdapter(claude_home=tmp_path)
    moved = tmp_path / "projects" / "-elsewhere" / "sid.jsonl"
    moved.parent.mkdir(parents=True)
    moved.write_text(_assistant_rec("claude-opus-4-8") + "\n", encoding="utf-8")
    prior = adapter.scan_transcript("/repo", "sid", None)
    assert prior is not None and prior.path == str(moved)
    resolved: list[str] = []
    real_resolve = ClaudeAdapter.transcript_path

    def counted(
        self: ClaudeAdapter, cwd: str, sid: str, config_dir: str | None = None
    ) -> Path | None:
        resolved.append(sid)
        return real_resolve(self, cwd, sid, config_dir)

    monkeypatch.setattr(ClaudeAdapter, "transcript_path", counted)
    fresh = ClaudeAdapter(claude_home=tmp_path)  # a new process: no in-memory memo
    assert fresh.scan_transcript("/repo", "sid", prior) is prior
    assert not resolved

    foreign = dataclasses.replace(prior, path=str(tmp_path / "other" / "sid.jsonl"))
    assert ClaudeAdapter(claude_home=tmp_path).scan_transcript("/repo", "sid", foreign) is not None
    moved.unlink()
    assert ClaudeAdapter(claude_home=tmp_path).scan_transcript("/repo", "sid", prior) is None
    assert resolved == ["sid", "sid"]


def test_scan_transcript_codex_marker_is_incremental_and_sticky(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker scan only reads the bytes appended since the last pass, and a marker
    already seen is never looked for again (it cannot un-happen)."""
    from command_center.adapters import claude as claude_mod

    adapter = ClaudeAdapter(claude_home=tmp_path)
    proj = tmp_path / "projects" / "-repo"
    proj.mkdir(parents=True)
    path = proj / "sid.jsonl"
    path.write_text(_rec(type="user", message={"role": "user", "content": "hi"}) + "\n", "utf-8")

    first = adapter.scan_transcript("/repo", "sid", None)
    assert first is not None and first.codex is False
    assert first.codex_scanned_to == first.size  # covered the whole file

    with path.open("a", encoding="utf-8") as handle:
        handle.write(_codex_marker_line())
    second = adapter.scan_transcript("/repo", "sid", first)
    assert second is not None and second.codex is True

    # Sticky: with the marker already recorded the scan is not run again at all.
    def _boom(*_args: object, **_kwargs: object) -> tuple[bool, int]:
        raise AssertionError("codex_marker_in_file must not run once the marker is known")

    monkeypatch.setattr(claude_mod, "codex_marker_in_file", _boom)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_assistant_rec("claude-fable-5") + "\n")
    third = adapter.scan_transcript("/repo", "sid", second)
    assert third is not None and third.codex is True
    assert third.codex_scanned_to == third.size


def test_todos(tmp_path: Path) -> None:
    adapter = ClaudeAdapter(claude_home=tmp_path)
    assert not adapter.todos("sid")
    task_dir = tmp_path / "tasks" / "sid"
    task_dir.mkdir(parents=True)
    (task_dir / "1.json").write_text(
        json.dumps({"subject": "first", "status": "completed"}), encoding="utf-8"
    )
    (task_dir / "2.json").write_text(
        json.dumps({"subject": "second", "status": "in_progress"}), encoding="utf-8"
    )
    assert adapter.todos("sid") == [("completed", "first"), ("in_progress", "second")]


def test_has_subagent_ignores_dot_claude_path_helpers(tmp_path: Path, monkeypatch) -> None:
    """An idle session whose only descendants are ``~/.claude/``-pathed helpers
    (the per-refresh statusline command, hook scripts) must NOT read as a subagent —
    the substring ``claude`` in their *path* used to flip an idle row to the green ▶.
    """
    from command_center.adapters import claude as claude_mod

    adapter = ClaudeAdapter(claude_home=tmp_path)
    # pid 100 (the session) -> 101 statusline helper -> (nothing claude-the-program)
    fake_tree = {
        100: [(101, "bash /home/user/.claude/statusline-command.sh")],
        101: [(102, "node /home/user/.claude/hooks/some-hook.js")],
    }
    monkeypatch.setattr(claude_mod, "_children_map", lambda: fake_tree)
    assert adapter.has_subagent(100) is False


def test_has_subagent_detects_real_claude_p_subagent(tmp_path: Path, monkeypatch) -> None:
    """A genuine ``claude -p …`` child (bare or absolute-path argv[0]) still counts."""
    from command_center.adapters import claude as claude_mod

    adapter = ClaudeAdapter(claude_home=tmp_path)
    bare = {100: [(101, "claude -p Summarize the transcript --model claude-haiku-4-5")]}
    monkeypatch.setattr(claude_mod, "_children_map", lambda: bare)
    assert adapter.has_subagent(100) is True

    absolute = {100: [(101, "/home/user/.bun/bin/claude -p do-thing")]}
    monkeypatch.setattr(claude_mod, "_children_map", lambda: absolute)
    assert adapter.has_subagent(100) is True

    # ccc's own CLI is not a subagent even though it lives under command-center.
    ccc = {100: [(101, "/home/user/.local/bin/ccc daemon")]}
    monkeypatch.setattr(claude_mod, "_children_map", lambda: ccc)
    assert adapter.has_subagent(100) is False


def test_has_background_task(tmp_path: Path, monkeypatch) -> None:
    """A live Bash-tool shell descendant (``shell-snapshots/snapshot-…``) is a
    background task; persistent helpers (MCP node, caffeinate) are not."""
    from command_center.adapters import claude as claude_mod

    adapter = ClaudeAdapter(claude_home=tmp_path)
    snap = "/home/user/.claude/shell-snapshots/snapshot-zsh-123.sh"
    # session 100 -> snapshot zsh -> the actual backgrounded command
    bg_tree = {
        100: [(101, f"/bin/zsh -c source {snap} 2>/dev/null || true && exec sleep 90")],
        101: [(102, "sleep 90")],
    }
    monkeypatch.setattr(claude_mod, "_children_map", lambda: bg_tree)
    assert adapter.has_background_task(100) is True

    # Only persistent helpers (MCP server, caffeinate) → NOT a background task.
    helpers = {
        100: [
            (201, "caffeinate -i -t 300"),
            (202, "npm exec @playwright/mcp@0.0.76 --cdp-endpoint http://localhost:9222"),
        ],
        202: [(203, "node /home/user/.npm/_npx/abc/playwright-mcp")],
    }
    monkeypatch.setattr(claude_mod, "_children_map", lambda: helpers)
    assert adapter.has_background_task(100) is False
    assert adapter.has_background_task(0) is False  # guard


def test_probe(tmp_path: Path) -> None:
    adapter = ClaudeAdapter(claude_home=tmp_path)
    assert adapter.probe() is False
    _write_session(tmp_path, os.getpid(), "s", "/c")
    assert adapter.probe() is True


# ---------------------------------------------------------------------------
# session_events (the normalized stream behind the full-session rendering)
# ---------------------------------------------------------------------------
def _events_transcript(home: Path, records: list[dict]) -> Path:
    proj = home / "projects" / "-Users-x-repo"
    proj.mkdir(parents=True, exist_ok=True)
    path = proj / "sid.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def test_events_in_file_pairs_tools_and_filters(tmp_path: Path) -> None:
    records: list[dict] = [
        {"type": "user", "message": {"role": "user", "content": "fix the failing test"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "secret reasoning"},
                    {"type": "text", "text": "Looking at the test."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "pytest -x"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": "1 failed"}],
                    },
                ],
            },
        },
        {
            "type": "assistant",
            "isSidechain": True,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "subagent chatter"}],
            },
        },
        {"type": "assistant", "message": {"role": "assistant", "content": "Fixed."}},
    ]
    events = events_in_file(_events_transcript(tmp_path, records))
    assert [e.kind for e in events] == ["prompt", "text", "tool", "text"]
    tool = events[2]
    assert tool.tool_name == "Bash"
    assert tool.tool_input == {"command": "pytest -x"}
    assert tool.tool_result == "1 failed"  # paired by tool_use_id
    joined = " ".join(e.text for e in events)
    assert "secret reasoning" not in joined  # thinking skipped
    assert "subagent chatter" not in joined  # sidechain skipped


def test_events_prompts_align_with_all_user_prompts(tmp_path: Path) -> None:
    """Prompt events use the SAME filter as all_user_prompts → identical (N) indexing."""
    lone_notification = "<task-notification><task-id>a</task-id></task-notification>"
    records: list[dict] = [
        {"type": "user", "message": {"role": "user", "content": "one"}},
        {"type": "user", "message": {"role": "user", "content": lone_notification}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
        {"type": "user", "message": {"role": "user", "content": "two"}},
    ]
    path = _events_transcript(tmp_path, records)
    adapter = ClaudeAdapter(claude_home=tmp_path)
    prompts = [e.text for e in events_in_file(path) if e.kind == "prompt"]
    assert prompts == adapter.all_user_prompts_in_file(path) == ["one", "two"]


def test_session_events_missing_transcript(tmp_path: Path) -> None:
    adapter = ClaudeAdapter(claude_home=tmp_path)
    assert not adapter.session_events("/Users/x/none", "missing")


# --------------------------------------------------------------------------- #
# pending_background_work — the switch-account / close veto's transcript evidence
# --------------------------------------------------------------------------- #
def _launch(task_id: str, *, agent: bool = False) -> str:
    """The tool-result record Claude Code writes when background work starts."""
    result: dict[str, object] = (
        {"status": "async_launched", "agentId": task_id} if agent else {"backgroundTaskId": task_id}
    )
    return _rec(
        type="user",
        toolUseResult=result,
        message={
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"tu-{task_id}", "content": "ok"}],
        },
    )


def _notice(task_id: str) -> str:
    return (
        f"<task-notification>\n<task-id>{task_id}</task-id>\n<status>completed</status>\n"
        "<summary>done</summary>\n</task-notification>"
    )


def test_pending_background_work_credits_every_notification_shape(tmp_path: Path) -> None:
    """A finished task is finished whichever record shape carried its notification.

    Claude Code ≤ 2.0 wrote an ``attachment`` of ``commandMode == "task-notification"``;
    current versions write a ``user`` record whose content IS the notification (a string,
    or text blocks), and one that lands mid-turn is queued first (``queue-operation``
    enqueue/remove). Knowing only the first shape reported 28 finished tasks as in flight
    and vetoed a switch (2026-09-05).
    """
    transcript = tmp_path / "t.jsonl"
    records = [
        _launch("b-att"),
        _launch("b-user-str"),
        _launch("b-user-blocks"),
        _launch("b-queued"),
        _launch("a-agent", agent=True),
        _launch("b-open"),
        _rec(
            type="attachment",
            attachment={
                "type": "queued_command",
                "prompt": _notice("b-att"),
                "commandMode": "task-notification",
            },
        ),
        _rec(
            type="user",
            userType="external",
            message={"role": "user", "content": _notice("b-user-str")},
        ),
        _rec(
            type="user",
            message={
                "role": "user",
                "content": [{"type": "text", "text": _notice("b-user-blocks")}],
            },
        ),
        _rec(type="queue-operation", operation="enqueue", content=_notice("b-queued")),
        _rec(
            type="queue-operation",
            operation="remove",
            reason="absorbed_mid_turn",
            content=_notice("b-queued"),
        ),
        _rec(type="user", message={"role": "user", "content": _notice("a-agent")}),
        # A prompt that merely QUOTES a task id is not a notification: b-open stays open.
        _rec(
            type="user",
            message={"role": "user", "content": "why is <task-id>b-open</task-id> slow?"},
        ),
        _rec(type="queue-operation", operation="enqueue", content="see <task-id>b-open</task-id>"),
    ]
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert pending_background_work(transcript) == ["b-open"]


def test_pending_background_work_taskstop_ends_a_task_and_malformed_is_unknown(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "t.jsonl"
    stop = _rec(
        type="assistant",
        message={
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "stop-1",
                    "name": "TaskStop",
                    "input": {"task_id": "b-1"},
                }
            ],
        },
    )
    stopped = _rec(
        type="user",
        message={
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "stop-1", "content": "ok"}],
        },
    )
    failed_stop = _rec(
        type="assistant",
        message={
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "stop-2",
                    "name": "TaskStop",
                    "input": {"task_id": "b-2"},
                }
            ],
        },
    )
    stop_error = _rec(
        type="user",
        message={
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "stop-2", "is_error": True, "content": "no"}
            ],
        },
    )
    records = [_launch("b-1"), _launch("b-2"), stop, stopped, failed_stop, stop_error]
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert pending_background_work(transcript) == ["b-2"]  # order kept, failed stop ≠ ended
    # A torn last line is the live process mid-write; a broken earlier record is unknown.
    transcript.write_text("\n".join(records) + '\n{"type": "user", "mess', encoding="utf-8")
    assert pending_background_work(transcript) == ["b-2"]
    transcript.write_text("\n".join([records[0], "{not json", records[1]]) + "\n", encoding="utf-8")
    assert pending_background_work(transcript) is None
    assert pending_background_work(tmp_path / "missing.jsonl") is None


# --------------------------------------------------------------------------- #
# keep-warm timers — disposable, never pending background work
# --------------------------------------------------------------------------- #
_KEEPWARM_CMD = "~/.claude/hooks/cc-keepwarm.sh 3000 /home/user/.claude/projects/p/s.jsonl"


def _bash_use(use_id: str, command: str) -> str:
    """The assistant record carrying a ``run_in_background`` Bash ``tool_use``."""
    return _rec(**_bg_bash_use(use_id, command, description="Re-arm keep-warm until 18:00"))


def test_pending_background_work_skips_a_keepwarm_timer(tmp_path: Path) -> None:
    """A keep-warm-only transcript has nothing pending; the timer is reported apart."""
    from command_center.adapters.claude import background_work_split

    transcript = tmp_path / "t.jsonl"
    records = [_bash_use("tu-kw", _KEEPWARM_CMD), _launch("kw")]
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert pending_background_work(transcript) == []
    assert background_work_split(transcript) == ([], ["kw"])


def test_pending_background_work_keeps_other_tasks_beside_a_keepwarm_timer(
    tmp_path: Path,
) -> None:
    """Only the keep-warm timer is exempt: a normal Bash task and an agent still count."""
    from command_center.adapters.claude import background_work_split

    transcript = tmp_path / "t.jsonl"
    records = [
        _bash_use("tu-kw", _KEEPWARM_CMD),
        _launch("kw"),
        _bash_use("tu-b-run", "pytest -q tests/test_x.py"),
        _launch("b-run"),
        _launch("a-agent", agent=True),
    ]
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert pending_background_work(transcript) == ["b-run", "a-agent"]
    assert background_work_split(transcript) == (["b-run", "a-agent"], ["kw"])
    # A finished keep-warm timer is neither pending nor reported as skipped.
    records.append(_rec(type="user", message={"role": "user", "content": _notice("kw")}))
    transcript.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert background_work_split(transcript) == (["b-run", "a-agent"], [])
    # Malformed stays unknown.
    transcript.write_text("\n".join([records[0], "{not json", records[1]]) + "\n", "utf-8")
    assert background_work_split(transcript) is None


def test_has_background_task_skip_keepwarm(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Bash-tool shell running only a keep-warm timer does not veto a switch.

    The Bash tool embeds the command in the shell's argv as ``eval '<command>'``. The
    status display (no ``skip_keepwarm``) still sees it as a background task.
    """
    from command_center.adapters import claude as claude_mod

    adapter = ClaudeAdapter()
    snap = "/home/user/.claude/shell-snapshots/snapshot-zsh-123.sh"
    shell = f"/bin/zsh -c source {snap} 2>/dev/null || true && eval '{_KEEPWARM_CMD}' < /dev/null"
    keepwarm_tree = {
        100: [(101, shell)],
        101: [(102, "/bin/bash /home/user/.claude/hooks/cc-keepwarm.sh 3000 x")],
        102: [(103, "sleep 300")],
    }
    monkeypatch.setattr(claude_mod, "_children_map", lambda: keepwarm_tree)
    assert adapter.has_background_task(100, skip_keepwarm=True) is False
    assert adapter.has_background_task(100) is True

    other = f"/bin/zsh -c source {snap} 2>/dev/null || true && eval 'sleep 90' < /dev/null"
    mixed_tree = {100: [(101, shell), (201, other)], 201: [(202, "sleep 90")]}
    monkeypatch.setattr(claude_mod, "_children_map", lambda: mixed_tree)
    assert adapter.has_background_task(100, skip_keepwarm=True) is True


def _jsonl(path: Path, *records: object) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_has_human_prompt_counts_a_user_record_without_origin(tmp_path: Path) -> None:
    """tp#2326 D3: older Claude Code wrote no origin, and such a prompt is human."""
    from command_center.adapters.claude import has_human_prompt

    plain = {"type": "user", "message": {"role": "user", "content": "[handoff] go"}}
    assert has_human_prompt(_jsonl(tmp_path / "a.jsonl", plain)) is True
    queued = {
        "type": "attachment",
        "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "go"},
    }
    assert has_human_prompt(_jsonl(tmp_path / "b.jsonl", queued)) is True


def test_has_human_prompt_ignores_tool_results_meta_and_junk(tmp_path: Path) -> None:
    from command_center.adapters.claude import has_human_prompt

    tool = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]},
    }
    meta = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "ctx"}}
    path = _jsonl(tmp_path / "t.jsonl", tool, meta, {"type": "assistant"})
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    assert has_human_prompt(path) is False
    assert has_human_prompt(tmp_path / "missing.jsonl") is False


def test_has_human_prompt_reads_only_the_first_bytes(tmp_path: Path) -> None:
    from command_center.adapters.claude import has_human_prompt

    meta = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "c"}}
    plain = {"type": "user", "message": {"role": "user", "content": "late prompt"}}
    path = _jsonl(tmp_path / "t.jsonl", meta, plain)
    first = len(json.dumps(meta)) + 1
    assert has_human_prompt(path, max_bytes=first) is False
    assert has_human_prompt(path) is True
