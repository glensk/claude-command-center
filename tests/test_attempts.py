"""The receipt of a start: what may have happened is never asked for a second time."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from command_center import attempts, terminal
from command_center.models import now_ms
from command_center.store import Store

SID = "aaaaaaaa-1111-4222-8333-944455556666"


@pytest.fixture(name="up")
def _up(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The machine has been up for an hour."""
    up = {"at": now_ms() - 3_600_000}
    monkeypatch.setattr(attempts, "_started_ms", lambda: up["at"])
    return up


def _take(kind: str = attempts.RESUME, **more: Any) -> tuple[bool, attempts.Attempt]:
    return attempts.take(SID, kind, "/acc/work", proof=more.pop("proof", lambda _a: False), **more)


def _age(ms: int) -> None:
    path = attempts.folder() / f"{SID}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "at": now_ms() - ms}))


@pytest.mark.usefixtures("up")
def test_the_file_has_the_form_that_two_programs_read() -> None:
    """Regression: another name or right of a field, and the other program reads 'open'."""
    mine, first = _take(process="7:Sat Jan  2 10:00:00 2027", terminal="T1")
    path = attempts.folder() / f"{SID}.json"
    doc = json.loads(path.read_text())
    assert mine and doc == {
        "version": 1, "session": SID, "kind": "resume", "request": first.request, "by": "old",
        "at": first.at, "step": "asked", "account": "/acc/work",
        "process": "7:Sat Jan  2 10:00:00 2027", "terminal": "T1", "detail": "",
    }  # fmt: skip
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    path.write_text(json.dumps({**doc, "by": "new"}))
    assert attempts.read(SID) == attempts.Attempt(**{**doc, "by": "new"})


@pytest.mark.usefixtures("up")
@pytest.mark.parametrize("text", ["{", "[]", '{"version": 2}', "{}"])
def test_what_cannot_be_read_counts_as_open(text: str) -> None:
    """Regression: a damaged receipt let a second tab open on one conversation."""
    _take()
    (attempts.folder() / f"{SID}.json").write_text(text)
    assert _take()[0] is False
    assert attempts.in_the_way(SID, proof=lambda _a: True) is not None


def test_an_open_one_keeps_others_away_until_it_is_settled(up: dict[str, int]) -> None:
    """Regression: an uncertain start was asked for a second time, or blocked for ever."""
    _, first = _take()
    assert _take(attempts.CHANGE) == (False, first)
    assert attempts.step(first, attempts.UNCERTAIN)
    assert _take()[0] is False
    assert _take(proof=lambda _a: True)[0]  # it is there: the next one may be asked for
    up["at"] = now_ms() + 1000  # the machine started after it: nothing is left of it
    assert _take()[0]


@pytest.mark.usefixtures("up")
def test_what_a_claim_or_a_living_process_guards_is_free_after_a_while() -> None:
    """Regression: a ticket whose tab never came could not be opened again."""
    _take(attempts.OPEN)
    assert not _take(attempts.OPEN)[0]
    _age(attempts.OPEN_WAIT_MS + 1000)
    assert _take(attempts.OPEN)[0]
    _, change = _take(attempts.CHANGE, first=attempts.ENDING, again=True)
    _age(attempts.ENDING_WAIT_MS + 1000)
    assert _take()[0]
    assert not attempts.step(change, attempts.TYPING)  # no longer the one on file


@pytest.mark.usefixtures("up")
def test_a_settled_step_stays_and_a_busy_lock_keeps_away(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a late 'uncertain' of the opener undid the 'done' of the started job."""
    _, first = _take(attempts.OPEN)
    attempts.job_settled(SID, attempts.DONE, process="9:x")
    assert not attempts.step(first, attempts.UNCERTAIN)
    held = attempts.read(SID)
    assert held is not None and (held.step, held.process) == ("done", "9:x")
    attempts.job_settled(SID, attempts.REFUSED)
    assert (attempts.read(SID) or first).step == "done"
    attempts.job_settled(SID, attempts.REFUSED, given_back=True)
    assert (attempts.read(SID) or first).step == "refused"
    assert not attempts.step(first, attempts.DONE)
    monkeypatch.setattr(attempts, "LOCK_WAIT_SEC", 0.0)
    with open(attempts.folder() / f"{SID}.lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _take()[0] is False


@pytest.mark.usefixtures("up")
def test_the_clean_up_leaves_what_is_written_right_now() -> None:
    """Regression: an old settled receipt was deleted while a new one took its place."""
    _, first = _take()
    attempts.step(first, attempts.DONE)
    path = attempts.folder() / f"{SID}.json"
    os.utime(path, (1, 1))
    with open(path.with_suffix(".lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert attempts.take("other", attempts.RESUME)[0] and path.exists()
    assert attempts.take("third", attempts.RESUME)[0] and not path.exists()


def test_a_folder_that_cannot_be_written_stops_no_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a full disk for the receipt stopped starts that worked before."""

    def broken(_attempt: attempts.Attempt) -> None:
        raise OSError("no space")

    monkeypatch.setattr(attempts, "_write", broken)
    assert _take()[0]


@pytest.mark.usefixtures("up")
def test_an_uncertain_tab_is_not_asked_for_twice_but_for_a_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression: a slow answer of the launcher gave one job two tabs."""
    opened: list[str] = []

    def tab(_command: str, **knobs: Any) -> str:
        opened.append(knobs["request_id"])
        return terminal.LaunchOutcome("term-open", uncertain=True, request_id=knobs["request_id"])

    monkeypatch.setattr(terminal, "_open_tab", tab)
    with Store() as store:
        store.create_draft(SID, str(tmp_path), "aim", prompt="p")
    assert terminal.start_job_launch(SID, backend="iterm")
    second = terminal.start_job_launch(SID, backend="iterm")
    held = attempts.read(SID)
    assert terminal.launch_uncertain(second) and held is not None
    assert opened == [held.request] and held.step == "uncertain"
    monkeypatch.setattr(terminal, "_job_row", lambda _sid: (None, True))
    terminal.start_job_launch(SID, backend="iterm")
    assert len(opened) == 2
