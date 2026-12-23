"""``ccc draft-check``: is a session's input box provably empty? (tp#3656)"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from bridgestub import SID, World, fixture_screen, run_cli

from command_center.bridge_target import draft_check


@pytest.mark.parametrize(
    ("fields", "state"),
    [
        ({"status": "busy"}, "empty"),  # the Stop hook asks while the turn still counts
        ({"status": "busy", "draft": fixture_screen("stray_one_char")}, "text"),
        ({"draft": None}, "unknown"),
        ({"draft": fixture_screen("busy_queued")}, "empty"),
        ({"draft_on": False}, "unknown"),
        ({"registered": False}, "unknown"),
        ({"identity": "changed"}, "unknown"),
        ({"backend": "terminal", "draft_on": False}, "unknown"),
        ({"backend": "", "status": "busy"}, "empty"),  # the iTerm tab
        ({"backend": "", "screen": fixture_screen("draft_one_line")}, "text"),
    ],
)
def test_the_states(tmp_path: Path, fields: dict[str, Any], state: str) -> None:
    """Only a readable, empty box is ``empty``; a refusal of any guard is never a proof."""
    world = World(tmp_path, **{"backend": "ghostty", **fields})
    assert draft_check(world.deps(), SID).state == state


def test_typing_is_seen_before_and_after_the_read(tmp_path: Path) -> None:
    """A key pressed while the screen was read must not pass as an empty box."""
    world = World(tmp_path, backend="ghostty")
    world.front, world.focused_tty, world.key_idle = "ghostty", world.tab_tty, 0.5
    before = draft_check(world.deps(), SID)
    assert (before.state, world.draft_reads) == ("typing", 0)

    world.key_idle = 3600.0
    real = world.draft_screen

    def _typed_meanwhile(tty: str) -> Any:
        world.key_idle = 0.1
        return real(tty)

    world.draft_screen = _typed_meanwhile  # type: ignore[method-assign]
    after = draft_check(world.deps(), SID)
    assert (after.state, world.draft_reads) == ("typing", 1)


def test_an_exception_is_unknown_and_never_quotes_the_box(tmp_path: Path) -> None:
    world = World(tmp_path, backend="ghostty")

    def _boom(tty: str) -> Any:
        del tty
        raise RuntimeError("SECRET draft")

    world.draft_screen = _boom  # type: ignore[method-assign]
    found = draft_check(world.deps(), SID)
    assert found.state == "unknown" and "SECRET" not in found.reason


def test_the_verb_prints_one_state_without_the_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 0 for every state, 2 for wrong usage; the draft never reaches the output."""
    world = World(tmp_path, backend="ghostty", draft=fixture_screen("draft_one_line"))
    code, env, err = run_cli(monkeypatch, capsys, world, ["draft-check", "-s", SID, "-j"])
    assert code == 0 and env is not None
    data = env.get("data", env)
    assert data["state"] == "text" and set(data) >= {"session_id", "state", "reason"}
    draft = "".join(c.ch for line in fixture_screen("draft_one_line").lines for c in line)
    assert data["reason"] not in draft and not err
    assert run_cli(monkeypatch, capsys, world, ["draft-check", "-s", "nope", "-j"])[0] == 2
    assert run_cli(monkeypatch, capsys, world, ["draft-check"])[0] == 2
