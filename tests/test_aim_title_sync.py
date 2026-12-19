"""tp#2211: an AIM change re-titles the session's tab (its OSC 2 window title), always."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest
from titlestub import SURFACE, TTY, osc_writes, titles

from command_center import cli, config, hooks, surface, tabsymbol
from command_center.models import Session
from command_center.store import Store


@pytest.mark.parametrize(
    ("aim", "words"),
    [
        ("tp#2172", "tp#2172"),  # ids only: the AIM itself, never the folder leaf
        ("tp#1363, #1364", "tp#1363, #1364"),
        ("fix decide: tp#1363", "fix decide"),  # words win (tp#1366)
        ("", ""),
        (None, ""),
    ],
)
def test_an_ids_only_aim_still_titles_the_tab(aim: str | None, words: str) -> None:
    assert tabsymbol.aim_title_words(aim) == words


def test_an_ids_only_aim_reaches_the_session_core() -> None:
    session = Session(session_id="s", cwd="/Users/x/repo", aim="tp#2172")
    assert tabsymbol._session_core(session, "⭐", config.Config(aim_in_tab_title=True)) == (
        "⭐ tp#2172"
    )


def test_set_aim_retitles_even_when_the_aim_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-setting the same AIM heals a drifted title (the tab -> AIM path relies on it)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    cfg = config.Config(
        aim_in_tab_title=True, aim_score_on_set=False, short_aim=False, future_files=False
    )
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    pushed: list[str | None] = []
    monkeypatch.setattr(tabsymbol, "push_title", lambda s, **_k: pushed.append(s.aim))
    args = argparse.Namespace(text="ship the parser", session="s1", first=False, by=None)
    assert cli.cmd_set_aim(args) == 0
    assert cli.cmd_set_aim(args) == 0
    assert pushed == ["ship the parser", "ship the parser"]


@pytest.fixture(name="tab")
def tab_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """A store with session ``s1`` on a recorded tty and surface; the OSC writes recorded."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True)
    with Store() as store:
        store.ensure("s1", cwd="/Users/x/repo")
        store.update_fields("s1", term_tty=TTY, term_surface=SURFACE)
    return osc_writes(monkeypatch)


def _set_aim(monkeypatch: pytest.MonkeyPatch, text: str, *, aim_in_tab_title: bool = False) -> int:
    cfg = config.Config(
        aim_in_tab_title=aim_in_tab_title,
        aim_score_on_set=False,
        short_aim=False,
        future_files=False,
    )
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    args = argparse.Namespace(text=text, session="s1", first=False, by=None)
    return cli.cmd_set_aim(args)


def test_set_aim_confirms_a_tab_that_shows_the_aim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tab: list[tuple[str, str]],
) -> None:
    assert _set_aim(monkeypatch, "ship it", aim_in_tab_title=True) == 0
    [title] = titles(tab)
    assert title.endswith(" ship it")
    assert f"{cli.AIM_TAB_TITLED}{title}" in capsys.readouterr().out.splitlines()
    got = Store().get("s1")
    assert got is not None and got.title_written == title


def test_set_aim_retitles_with_both_title_keys_off_but_confirms_no_aim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tab: list[tuple[str, str]],
) -> None:
    """Not gated on the keys (like the ``/aim`` intercept); the core then shows no AIM."""
    assert _set_aim(monkeypatch, "ship it") == 0
    [title] = titles(tab)
    assert title.endswith("repo")  # the folder, not the AIM
    assert "ship it" not in title
    assert cli.AIM_TAB_TITLED not in capsys.readouterr().out


@pytest.mark.parametrize("why", ["frozen", "done"])
def test_set_aim_confirms_nothing_for_a_frozen_or_done_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tab: list[tuple[str, str]],
    why: str,
) -> None:
    """push_title skips the tab, so the caller (iterm-set-tabtitle.py) must title it."""
    if why == "frozen":
        from command_center import session_names

        monkeypatch.setattr(session_names, "titles_frozen", lambda _s: True)
    else:
        with Store() as store:
            store.update_fields("s1", done=True)
    assert _set_aim(monkeypatch, "ship it", aim_in_tab_title=True) == 0
    assert not tab
    assert cli.AIM_TAB_TITLED not in capsys.readouterr().out


def test_set_aim_confirms_nothing_when_the_title_write_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tab: list[tuple[str, str]],
) -> None:
    del tab
    monkeypatch.setattr(surface, "_write_tty", lambda _tty, _payload: False)
    assert _set_aim(monkeypatch, "ship it", aim_in_tab_title=True) == 0
    assert cli.AIM_TAB_TITLED not in capsys.readouterr().out
    got = Store().get("s1")
    assert got is not None and not got.title_written


def test_session_start_titles_the_tab_with_the_launch_aim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launcher's AIM is stored BEFORE the title is seeded, so the first title shows it."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_SESSION_AIM", "tp#2172")
    monkeypatch.setenv("ITERM_SESSION_ID", "w1t16p1:UUID")
    cfg = config.Config(aim_in_tab_title=True, aim_score_on_set=False)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    seeded: list[str | None] = []

    def seed(_key: str | None, _cwd: str, *, session: Session, **_k: Any) -> str:
        seeded.append(session.aim)
        return "⭐"

    monkeypatch.setattr(tabsymbol, "seed_title", seed)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    assert seeded == ["tp#2172"]
    got = Store().get("s1")
    assert got is not None and got.aim == "tp#2172"
