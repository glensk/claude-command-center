"""The call count writes names only, cleans up after itself and never changes a call."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from command_center import callcount, cli, entrypoint

SECRET = "hunter2"


@pytest.fixture(name="home")
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An app home in use, behind a ``cli`` that answers 7."""
    app = tmp_path / "ccc-home" / "command-center"
    app.mkdir(parents=True)
    monkeypatch.setenv("CCC_HOME", str(app.parent))
    monkeypatch.delenv("CCC_NO_COUNT", raising=False)
    monkeypatch.setattr(cli, "main", lambda _args: 7)
    return app


def _lines(home: Path) -> list[dict[str, Any]]:
    files = sorted((home / "calls").glob("*.jsonl"))
    return [json.loads(line) for file in files for line in file.read_text().splitlines()]


@pytest.mark.parametrize(
    ("argv", "verb", "word", "options"),
    [
        (["set-aim", SECRET, "--session", SECRET, "-b", "tool"], "set-aim", None, ["--session"]),
        (["set-aim", f"--session={SECRET}", f"-b{SECRET}"], "set-aim", None, ["--session"]),
        (["hook", "pre-tool-use"], "hook", "pre-tool-use", []),
        (["hook", SECRET], "hook", None, []),
        ([SECRET, f"--{SECRET}", f"/{SECRET}"], "?", None, ["?"]),
        (["set-aim", "--", f"-{SECRET}", "--json"], "set-aim", None, []),
        (["tui"], "tui", None, []),
        ([], "", None, []),
    ],
)
def test_a_call_leaves_one_line_without_values(
    home: Path, argv: list[str], verb: str, word: str | None, options: list[str]
) -> None:
    """A prompt, path or secret on the command line that ends up in the count's file."""
    assert entrypoint.main(argv) == 7
    (line,) = _lines(home)
    assert SECRET not in json.dumps(line)
    expected = [*options, "-b"] if any(arg.startswith("-b") for arg in argv) else options
    assert (line["v"], line.get("e"), line["o"]) == (verb, word, expected)
    assert ("cpu" in line) == (verb not in ("", "tui"))  # those two are written at their start


def test_a_raising_call_is_counted_and_still_raises(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Argument errors leave by ``SystemExit``: they are starts too, with their own code."""

    def refuse(_args: list[str]) -> int:
        raise SystemExit(2)

    monkeypatch.setattr(cli, "main", refuse)
    with pytest.raises(SystemExit, match="2"):
        entrypoint.main(["quota", "-j"])
    assert [(line["v"], line["o"]) for line in _lines(home)] == [("quota", ["-j"])]


@pytest.mark.parametrize("case", ["read-only", "a file", "switched off", "no app home"])
def test_a_call_that_cannot_be_counted_answers_as_ever(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """A full or locked folder that fails a call, or prints into its output."""
    if case == "read-only":
        (home / "calls").mkdir(mode=0o500)
    elif case == "a file":
        (home / "calls").write_text("")
    elif case == "switched off":
        monkeypatch.setenv("CCC_NO_COUNT", "1")
    else:
        home.rmdir()
    assert entrypoint.main(["quota", "-j"]) == 7
    assert capsys.readouterr() == ("", "")
    assert not list(home.glob("calls/*"))
    assert home.exists() == (case != "no app home")


def test_the_first_line_of_a_day_removes_old_days_only(home: Path) -> None:
    """Files that pile up for ever, or a neighbour's file removed with them."""
    folder = home / "calls"
    folder.mkdir()
    days = {n: time.strftime("%Y-%m-%d", time.localtime(time.time() - n * 86400)) for n in (13, 16)}
    for name in (f"{days[13]}.jsonl", f"{days[16]}.jsonl", "notes.jsonl", f"{days[16]}.txt"):
        (folder / name).write_text("")
    entrypoint.main(["quota"])
    today = time.strftime("%Y-%m-%d")
    left = {f"{days[13]}.jsonl", f"{today}.jsonl", "notes.jsonl", f"{days[16]}.txt"}
    assert set(os.listdir(folder)) == left


@pytest.mark.parametrize(
    ("argv", "name"),
    [
        (["/opt/x/python3.14", "-I", "/opt/y/worker.py", SECRET], "worker.py"),
        (["python3", "-c", SECRET], "python3"),
        (["-zsh"], "zsh"),
        (["/bin/sh", "-c", SECRET], "sh"),
        (["perl", "-E", SECRET], "perl"),
        (["bash", "-s", SECRET], "bash"),
        (["shred", SECRET], "shred"),
        ([f"title: {SECRET}"], "?"),
        ([], "?"),
    ],
)
def test_program_name_holds_no_argument(argv: list[str], name: str) -> None:
    """Code or a value after an interpreter taken for the name of a script."""
    assert callcount.program_name(argv) == name


def test_the_calling_program_is_found() -> None:
    """A parent lookup that broke silently: every line would say ``?``."""
    assert callcount._parent() != "?"


def test_every_word_of_the_parser_is_listed() -> None:
    """A new command or option that the count would only know as ``?``: add it to the lists."""
    words: dict[str, set[str]] = {}
    options: set[str] = set()

    def walk(parser: argparse.ArgumentParser, verb: str | None) -> None:
        for action in parser._actions:
            options.update(action.option_strings)
            if isinstance(action, argparse._SubParsersAction):
                words.setdefault(verb or "", set()).update(action.choices)
                for name, child in action.choices.items():
                    walk(child, verb or name)
            elif action.choices and not action.option_strings:
                words.setdefault(verb or "", set()).update(action.choices)

    walk(cli.build_parser(), None)
    assert words.pop("") <= callcount.VERBS
    assert options <= callcount.OPTIONS
    assert words == {verb: set(text.split()) for verb, text in callcount.SECOND_WORDS.items()}
