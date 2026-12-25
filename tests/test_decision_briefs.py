"""The decision brief of every open ``You [decision]`` line reaches the handoff by code."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from scrubstub import DUMMY_VALUE, PLACEHOLDER, stub_scrubber

from command_center import decision_briefs, handoff_doc, handoff_facts, planned_break
from command_center.continue_session import Source
from command_center.store import Store

SID = "sess-briefs"
ONE_LINE = (
    "**Decision brief** (tp#7): Background: the trial needs a colour, code word amber.\n"
    "Building: nothing. Recommendation: blue.\n\nUndo: choose again."
)
COLOUR = "- You [decision]: blue (recommended) or green, for tp#7"


def _todo(*lines: str) -> str:
    return "\n".join(["## To-do list", "", *lines, "- Session done when: all is done · ~16:46"])


def _transcript(tmp_path: Path, *replies: str) -> Path:
    path = tmp_path / f"{SID}.jsonl"
    rows = [
        {
            "type": "assistant",
            "isSidechain": reply.startswith("SIDE"),
            "timestamp": f"2026-01-01T10:{n:02d}:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]},
        }
        for n, reply in enumerate(replies)
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _handoff(tmp_path: Path, transcript: Path) -> tuple[str, dict[str, Any]]:
    """The composed handoff of a session whose model part does not mention the brief."""
    stub = stub_scrubber(tmp_path)
    src = Source(session_id=SID, cwd="/repo", config_dir="/cfg/work", transcript=transcript)
    adapter: Any = object()
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        scrubber = handoff_facts.Scrubber(stub.scrub_cmd)
        doc = handoff_facts.collect(adapter, store, src, specs_config=[], scrubber=scrubber)
    model = handoff_doc.parse_model_file(
        "\n".join(f"## {title}\n\nnothing\n" for title in handoff_doc.MODEL_SECTIONS)
    )
    result, composed = handoff_doc.compose_checked(
        model, doc, ref=SID, model_path="m.md", scrub_policy=stub.scrub_cmd
    )
    assert result.ok, result.errors
    return result.text or composed.text, doc


def test_the_handoff_carries_a_brief_the_model_left_out(tmp_path: Path) -> None:
    """The line was repeated without its brief and the model did not copy it: the successor
    got the bare question. Every line of the brief arrives, scrubbed."""
    secret = f"{ONE_LINE}\nChecked: {DUMMY_VALUE}"
    text, _doc = _handoff(
        tmp_path, _transcript(tmp_path, f"{secret}\n\n{_todo(COLOUR)}", _todo(COLOUR))
    )
    for part in ("code word amber", "Recommendation: blue", "Undo: choose again", PLACEHOLDER):
        assert part in text
    assert DUMMY_VALUE not in text and "NOT FOUND" not in text


def test_a_brief_that_is_not_found_is_named_and_does_not_stop_the_handoff(
    tmp_path: Path,
) -> None:
    """Silence would read as "there was no brief"; a warning would refuse a planned break."""
    text, doc = _handoff(tmp_path, _transcript(tmp_path, _todo(COLOUR)))
    assert "decision brief NOT FOUND for `You [decision]: blue (recommended) or green" in text
    doc["facts"] = [f for f in doc["facts"] if f["kind"] == "decision_brief"]
    assert planned_break.facts_refusal([], doc) == ""


SECTION = (
    "## Decision briefs\n\n**D1 Colour**\na) blue\nBackground: walls.\n\n"
    "**D2 Size**\nBackground: doors."
)
D1, D2 = "1. `You [decision]: colour, for tp#7 (brief D1)`", "2. `You [decision]: size (brief D2)`"


@pytest.mark.parametrize(
    ("replies", "want"),
    [
        # several decisions, the lines later in another order and with another bracket
        (
            [f"{SECTION}\n\n{_todo(D1, D2)}", _todo(D2, D1.replace("D1", "D1 above"))],
            [("doors", False), ("walls", False)],
        ),
        # the number is used again for another question: the line keeps its own brief
        (
            [
                f"{SECTION}\n\n{_todo(D1)}",
                "**Decision brief D1: lamp**\nBackground: light.\n\n"
                + _todo(D1, "- You [decision]: lamp, for tp#8 (brief D1)"),
            ],
            [("walls", False), ("light", True)],
        ),
        # titled heads, two parts, a brief in a message of its own before the list
        (
            [
                "**Decision brief (D7)**\nBackground: jobs.\n\n"
                "**Decision brief (D7, second part)**\nUndo: easy.",
                _todo("- You [decision]: jobs for tp#7 (brief D7)"),
            ],
            [("jobs.\n\n**Decision brief (D7, second part)**\nUndo: easy.", False)],
        ),
        # the same item, other words: carried, but marked
        (
            [f"{ONE_LINE}\n\n{_todo(COLOUR)}", _todo("- You [decision]: b/g, tp#7")],
            [("amber", True)],
        ),
        # the brief of another question, numbered or about another item, is not taken
        (
            [f"{SECTION}\n\n{_todo('- You [decision]: lamp, tp#9')}"],
            [("", False)],
        ),
        ([f"**Decision brief**\nIt is about tp#8.\n\n{_todo(COLOUR, COLOUR)}"], [("", False)] * 2),
        # a subagent's brief is not the session's; an answered question is not open
        ([f"SIDE\n{ONE_LINE}", _todo(COLOUR)], [("", False)]),
        ([f"{ONE_LINE}\n\n{_todo(COLOUR)}", _todo("- You [sudo]: run it")], []),
    ],
)
def test_each_open_line_gets_its_own_brief(
    tmp_path: Path, replies: list[str], want: list[tuple[str, bool]]
) -> None:
    """A wrong brief is worse than none: the pairing goes by line, number and item."""
    got = decision_briefs.collect(_transcript(tmp_path, *replies))
    assert [g["uncertain"] for g in got] == [unsure for _word, unsure in want]
    for one, (word, _unsure) in zip(got, want, strict=True):
        assert word in one["brief"] and bool(word) == bool(one["brief"])


def test_a_brief_comes_from_the_record_or_from_the_handoff_before(tmp_path: Path) -> None:
    """The session never wrote the brief itself: it took the question over, or it was filed."""
    transcript = _transcript(
        tmp_path, _todo(COLOUR, "- You [decision]: x (tp#8/Q2)", "- You [decision]: y (tp#9/Q1)")
    )
    question = {"text": "x?", "background": "from the item", "option_details": []}
    facts = [
        {"kind": "question", "fields": {"tp_id": 8, "index": 2, "detail": question}},
        {
            "kind": "you_line",
            "fields": {"text": "You [decision]: y (tp#9/Q1)", "decision": True, "brief": "card"},
        },
    ]
    (tmp_path / "before").mkdir()
    before = decision_briefs.collect(
        _transcript(tmp_path / "before", f"{ONE_LINE}\n\n{_todo(COLOUR)}")
    )
    inherited = [{"kind": "decision_brief", "fields": fields} for fields in before]
    got = decision_briefs.collect(transcript, facts, inherited)
    assert [g["uncertain"] for g in got] == [False] * 3
    assert "amber" in got[0]["brief"] and "from the item" in got[1]["brief"]
    assert got[2]["brief"] == "card"


def test_the_deepest_cut_keeps_the_start_of_a_brief_and_its_key() -> None:
    """At the last size tier a long brief is shortened with the command key, not dropped."""
    fields = {"question": "q", "brief": "Background: start\n" + "x" * 3000}
    fact = handoff_facts.rec("decision_brief", "decision_brief:1", "Open items and questions", 0)
    doc = {"facts": [{**fact, "fields": fields}]}
    model = handoff_doc.parse_model_file(
        "\n".join(f"## {title}\n\nnothing\n" for title in handoff_doc.MODEL_SECTIONS)
    )
    text = handoff_doc.compose(model, doc, level=handoff_doc.MAX_LEVEL, facts_cap=100).text
    assert "Background: start" in text and "(cut) -k decision_brief:1" in text
    assert text.count("x") < 1300


def test_a_brief_moved_out_for_size_leaves_its_question_and_command(tmp_path: Path) -> None:
    """Many open lines pushed the briefs into the sidecar and nothing in the handoff named the
    questions. The last reply stays longer than any brief."""
    where = "Open items and questions"
    ref = "0f8c2f0e-1111-4222-8333-444455556666"
    briefs = [
        {"question": f"Q{n} " + "é" * 300, "brief": f"Background: B{n} " + "y" * 3900}
        for n in (1, 2, 3)
    ]
    facts = [
        *(handoff_facts.rec("you_line", f"y{n}", where, 0, text="w" * 400) for n in range(80)),
        handoff_facts.rec("last_reply", "last_reply", where, 0, text="REPORT " + "z" * 9000),
        *(
            handoff_facts.rec("decision_brief", f"decision_brief:{n}", where, 0, **fields)
            for n, fields in enumerate(briefs, 1)
        ),
    ]
    model = handoff_doc.parse_model_file(
        "\n".join(f"## {title}\n\nnothing\n" for title in handoff_doc.MODEL_SECTIONS)
    )
    result, composed = handoff_doc.compose_checked(
        model,
        {"facts": facts},
        ref=ref,
        model_path="m.md",
        scrub_policy=stub_scrubber(tmp_path).scrub_cmd,
    )
    assert result.ok, result.errors
    moved = [n for n in (1, 2, 3) if f"Background: B{n}" in composed.rest]
    assert moved
    for n in moved:
        (line,) = [
            ln for ln in composed.text.splitlines() if ln.startswith(f"- `You [decision]: Q{n}")
        ]
        assert line.endswith(
            f"brief moved for size: ccc continue-session facts {ref} -k decision_brief:{n}"
        )
        assert len(line.encode()) <= handoff_doc.FLOOR_LINE_BYTES
    assert "REPORT" in composed.text and f"facts {ref} -k last_reply)" in composed.text
    assert 1000 < composed.text.count("z") < handoff_doc.BRIEF_FLOOR_BYTES
