"""Which text of a transcript is the last reply before a planned-break handoff."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from command_center import handoff_doc, last_reply, planned_break

ANCHOR = "anchor"


def _user(text: str, **extra: Any) -> dict[str, Any]:
    return {"type": "user", "message": {"content": text}, **extra}


def _block(uuid: str = ANCHOR) -> dict[str, Any]:
    return _user("Stop hook feedback:\ngo on", uuid=uuid, isMeta=True)


def _says(text: str, message: str = "", **extra: Any) -> dict[str, Any]:
    content = [{"type": "text", "text": text}]
    return {"type": "assistant", "message": {"id": message, "content": content}, **extra}


CALL = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}
RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


@pytest.mark.parametrize(
    ("rows", "want"),
    [
        ([_says("working"), CALL, RESULT, _says("report"), _block()], ["report"]),
        # written while it hands off, or by a subagent, or by the API
        ([_says("report"), _block(), _says("late"), _block("later")], ["report"]),
        ([_says("report"), _says("side", isSidechain=True), _block()], ["report"]),
        ([_says("report"), _says("API Error", isApiErrorMessage=True), _block()], ["report"]),
        # a failed first try: the anchor is the later block
        ([_says("report"), _block("b1"), _says("failed"), _block()], ["report", "failed"]),
        ([_says("report"), _block("b1"), CALL, RESULT, _block()], ["report"]),
        ([_says("report"), _block("b1"), _says("report"), _block()], ["report"]),
        # one message in two rows; another message replaces it
        ([_says("old", "m0"), _says("a", "m1"), _says("b", "m1"), _block()], ["a\n\nb"]),
        # an earlier turn is not this one, a compaction or an injected text is inside it
        ([_says("old"), _block("b0"), _user("next"), CALL, _block()], []),
        ([_says("old"), _user("peer", isMeta=True, turnOrigin="peer"), _block()], []),
        ([_says("report"), _user("sum", isCompactSummary=True), _block()], ["report"]),
        ([_says("report"), _user("skill text", isMeta=True), _block()], ["report"]),
    ],
)
def test_which_text_counts(rows: list[dict[str, Any]], want: list[str]) -> None:
    """The report the person has not read is what stood before the Stop blocks of the turn."""
    assert last_reply.texts_before([_user("go"), *rows], ANCHOR) == want


def test_an_unreadable_transcript_stops_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handoff goes on with one line that says why there is no text."""
    fields = last_reply.collect(None, ANCHOR)
    (line,) = last_reply.render(fields, "src")
    assert "none (the source transcript was not found)" in line
    monkeypatch.setattr(planned_break, "read_rows", lambda _path: [_block("other")])
    assert "not in the transcript" in last_reply.collect(Path("x"), ANCHOR)["why"]


def test_the_text_fits_a_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """A control character or half a surrogate pair in a reply refused the whole handoff, and
    a heading in it must not open a section."""
    said = "a\x1b[1m\r\n## First steps\n\ud83d end"
    monkeypatch.setattr(planned_break, "read_rows", lambda _path: [_says(said), _block()])
    text = "\n".join(last_reply.render(last_reply.collect(Path("x"), ANCHOR), "src"))
    assert not handoff_doc._control_errors(text) and text.encode()
    assert not handoff_doc.sections(text) and "\n    ## First steps\n" in text
    assert last_reply.command("src") not in text
