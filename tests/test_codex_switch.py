"""Tests for ``command_center.codex_switch``: trigger, hook input and seats."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from codexswitchstub import THREAD, _three

from command_center import codex_switch as cs
from command_center import config

pytestmark = pytest.mark.usefixtures("_records_under_tmp")


# --------------------------------------------------------------------------- #
# trigger + hook input
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (" /switch", (True, "", False)),
        ("/switch", (True, "", False)),
        ("//switch", (True, "", False)),
        ("/switch/", (True, "", False)),
        ("switch", (True, "", False)),
        ("SWITCH de", (True, "de", False)),
        (" /switch gl! ", (True, "gl", True)),
        ("/switch albert@example.org", (True, "albert@example.org", False)),
        (" /switch de/quit", (False, "", False)),  # a stray `/quit` never looks like a seat
        ("/switch de extra", (False, "", False)),
        ("switch the cluster to the new node pool", (False, "", False)),
        ("please /switch", (False, "", False)),
        ("", (False, "", False)),
    ],
)
def test_switch_target(prompt: str, expected: tuple[bool, str, bool]) -> None:
    assert cs.switch_target(prompt) == expected


def test_parse_hook_input_reads_the_fields() -> None:
    raw = json.dumps(
        {
            "session_id": THREAD,
            "turn_id": "t",
            "transcript_path": "/x/sessions/2026/09/11/rollout-1-abc.jsonl",
            "cwd": "/repo",
            "hook_event_name": "UserPromptSubmit",
            "prompt": " /switch",
        }
    )
    hook = cs.parse_hook_input(raw)
    assert (hook.session_id, hook.cwd, hook.prompt) == (THREAD, "/repo", " /switch")


@pytest.mark.parametrize("raw", ["", "not json", "[1]", json.dumps({"hook_event_name": "Stop"})])
def test_parse_hook_input_refuses_junk(raw: str) -> None:
    with pytest.raises(ValueError):
        cs.parse_hook_input(raw)


def test_home_of_transcript() -> None:
    assert cs.home_of_transcript("/Users/a/.codex/sessions/2026/09/11/rollout-x.jsonl") == Path(
        "/Users/a/.codex"
    )
    assert cs.home_of_transcript("relative/sessions/2026/09/11/r.jsonl") is None
    assert cs.home_of_transcript("/Users/a/.codex/other/2026/09/11/r.jsonl") is None
    assert cs.home_of_transcript("") is None


# --------------------------------------------------------------------------- #
# seats
# --------------------------------------------------------------------------- #


def test_seat_aliases_parse_tolerantly() -> None:
    assert cs.seat_aliases(["work=default", "GL=private", "junk", "=x", "y=", "gl=de"]) == {
        "work": "default",
        "gl": "private",
    }


def test_codex_seat_aliases_is_a_known_config_key() -> None:
    assert "codex_seat_aliases" in config.DEFAULTS
    assert config.load_config().codex_seat_aliases == []


def test_resolve_seat_by_label_alias_and_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seats = _three(tmp_path)
    aliases = {"work": "default", "gl": "private"}
    monkeypatch.setattr(
        cs, "seat_email", lambda seat: {"de": "a.de@example.org"}.get(seat.label, "")
    )
    assert cs.resolve_seat("de", seats, aliases).label == "de"
    assert cs.resolve_seat("WORK", seats, aliases).label == "default"
    assert cs.resolve_seat("gl", seats, aliases).label == "private"
    assert cs.resolve_seat("A.DE@example.org", seats, aliases).label == "de"
    with pytest.raises(cs.SwitchError, match="unknown seat 'nope'"):
        cs.resolve_seat("nope", seats, aliases)


def test_next_seat_follows_the_oracle_and_skips_the_current(tmp_path: Path) -> None:
    seats = _three(tmp_path)
    assert cs.next_seat(seats[0], seats, ["default", "de", "private"]).label == "de"
    assert cs.next_seat(seats[2], seats, ["de", "private"]).label == "private"
    with pytest.raises(cs.SwitchError, match="no other seat has headroom"):
        cs.next_seat(seats[0], seats, ["default"])
    with pytest.raises(cs.SwitchError, match="no other seat"):
        cs.next_seat(seats[0], seats, [])


def test_seats_drops_codex_home_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "pinned"))
    monkeypatch.setattr(config, "codex_homes", lambda: {"default": tmp_path / ".codex"})
    assert [seat.label for seat in cs.seats()] == ["default"]
    assert "CODEX_HOME" not in os.environ
