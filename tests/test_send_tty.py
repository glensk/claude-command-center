"""``ccc send`` / ``ccc answer`` into a tty terminal (Ghostty, Terminal.app; tp#3467 B9).

The guard table of the non-iTerm input-box guard runs through :func:`bridgestub.run_cli`
with a fake :class:`World` whose session lives in a Ghostty tab: nothing types into a real
terminal, the external launcher and the draft read are fakes.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bridgestub import PID, SID, TTY, World, fixture_screen, run_cli, turn_end, user

from command_center import bridge_target, composer, screenread, terminal, termopen
from command_center.bridge_target import held_notice, parse_tty_tab, tty_tab
from command_center.input_ledger import LedgerSpec
from command_center.snapshot import PsRow

TAB = f"tty:ghostty:{TTY}"


def _world(tmp_path: Path, **kw: Any) -> World:
    world = World(tmp_path, backend=kw.pop("backend", "ghostty"), **kw)
    world.write(user("earlier"), *turn_end())
    world.on_text = lambda w, text: w.write(user(text))
    return world


def _send(world: World, mp: pytest.MonkeyPatch, cap: pytest.CaptureFixture[str]) -> Any:
    return run_cli(mp, cap, world, ["send", "-s", SID, "-j"], stdin="hello")


@pytest.mark.parametrize(
    ("setup", "want"),
    [
        # focused + typing: Ghostty in front, a key 1 s ago, the target its focused tty
        ({"front": "ghostty", "key_idle": 1.0, "focused_tty": TTY}, ("user_active", None)),
        # the hosting terminal's focused tty unknown while typing: "maybe" holds too
        ({"front": "ghostty", "key_idle": 1.0, "focused_tty": None}, ("user_active", None)),
        ({"status": "busy"}, ("input_not_ready", "not_idle")),
        # a shell after the turn: only the restart park and its last look may go past it
        ({"status": "shell"}, ("input_not_ready", "not_idle")),
        ({"draft": fixture_screen("draft_one_line")}, ("input_not_empty", None)),
        ({"draft_on": False}, ("input_not_ready", "unavailable")),
        ({"draft": None}, ("input_not_ready", "unreadable")),
        ({"backend": "terminal"}, ("no_input_channel", None)),
        ({"channel": False}, ("no_input_channel", None)),
        ({"identity": "mismatch"}, ("stale_tab", None)),
        ({"identity": "none"}, ("stale_tab", None)),
        ({"identity": "unreadable"}, ("ps_unreadable", None)),
        ({"fg_pid": 9999}, ("foreground_not_claude", None)),
    ],
)
def test_tty_send_refuses_without_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup: dict[str, Any],
    want: tuple[str, str | None],
) -> None:
    """Each row of the non-iTerm guard table refuses and types nothing (tp#3467 B9)."""
    world = _world(tmp_path, backend=setup.pop("backend", "ghostty"))
    for key, value in setup.items():
        setattr(world, key, value)
    code, draft_check = want
    rc, env, _err = _send(world, monkeypatch, capsys)
    assert rc == 1 and env is not None and env["error"]["code"] == code, env
    if draft_check is not None:
        assert env["data"]["draft_check"] == draft_check
    assert not world.texts


def test_tty_send_types_into_an_empty_waiting_composer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty Ghostty composer on an idle session (and the user away) gets the text."""
    world = _world(tmp_path)
    world.send_result = ("term-open", "sent")
    rc, env, _err = _send(world, monkeypatch, capsys)
    assert rc == 0 and env is not None and env["data"]["outcome"] == "accepted", env
    assert env["data"]["channel"] == "term-open"
    assert world.texts == ["hello"] and world.draft_reads == 1


def test_tty_send_partial_is_unknown_and_never_retyped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A partial / uncertain launcher reply is the partial-delivery outcome, typed once."""
    world = _world(tmp_path)
    world.on_text = None
    world.send_result = ("term-open", "partial")
    rc, env, _err = _send(world, monkeypatch, capsys)
    assert rc == 1 and env is not None and env["error"]["code"] == "delivery_unknown"
    assert world.texts == ["hello"]


def test_only_the_restart_park_types_into_a_session_that_is_not_idle(tmp_path: Path) -> None:
    """The pasting daemon paths refuse a ``shell`` session as before, and no caller but the
    restart park and its last look hands the waits proof to a guard."""
    world = _world(tmp_path, status="shell")
    ledger = LedgerSpec("await_paste", "automation")
    result = bridge_target.guarded_paste(world.deps(), world.live(), "hello", ledger=ledger)
    assert result.refusal == "input_not_ready" and not world.texts
    passing = set()
    for path in Path(bridge_target.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and any(k.arg == "waits_only" for k in node.keywords):
                passing.add((path.stem, ast.unparse(node.func).rpartition(".")[2]))
    assert passing == {
        ("bridge_target", "_guard_input_tty"),
        ("bridge_send", "guard_input_empty"),  # run_send hands on what the park gave it
        ("reboot_park", "run_send"),
        ("reboot_park", "guard_input_empty"),
        ("prepare_restart", "guard_input_empty"),
    }


def test_tab_keys_and_held_wording() -> None:
    assert parse_tty_tab(tty_tab("ghostty", TTY)) == ("ghostty", TTY)
    assert parse_tty_tab("w0t1p0:AAAA") is None and parse_tty_tab("tty:ghostty:x") is None
    notice = held_notice("input_not_ready", {"draft_check": "unavailable"}, "abc")
    assert "no draft check" in notice


@pytest.mark.parametrize(
    ("rc", "out", "want"),
    [
        (0, '{"outcome": "delivered"}', termopen.DELIVERED),
        (0, '{"outcome": "ok"}', termopen.DELIVERED),
        (5, '{"outcome": "partial"}', termopen.PARTIAL),
        (3, '{"outcome": "refused"}', termopen.REFUSED),
        (2, "", termopen.REFUSED),
        (4, '{"outcome": "uncertain"}', termopen.UNCERTAIN),
        (0, "not json", termopen.UNCERTAIN),
    ],
)
def test_classify_drive(rc: int, out: str, want: str) -> None:
    assert termopen.classify_drive(rc, out, "").outcome == want


@pytest.mark.parametrize(
    ("outcome", "want"),
    [
        (termopen.DELIVERED, ("term-open", "sent")),
        (termopen.PARTIAL, ("term-open", "partial")),
        (termopen.UNCERTAIN, ("term-open", "partial")),
        (termopen.REFUSED, ("", "none")),
    ],
)
def test_term_send_text_never_reports_a_maybe_as_nothing(
    monkeypatch: pytest.MonkeyPatch, outcome: str, want: tuple[str, str]
) -> None:
    """Uncertain maps to partial: something may have gone out, so no caller retypes it."""
    seen: list[tuple[str, str, str]] = []

    def fake(tty: str, backend: str, text: str, **_kw: Any) -> termopen.DriveResult:
        seen.append((tty, backend, text))
        return termopen.DriveResult(outcome)

    monkeypatch.setattr(termopen, "send_input", fake)
    assert terminal.term_send_text("ghostty", TTY, "hi") == want
    assert seen == [(TTY, "ghostty", "hi")]


def test_drive_puts_text_on_stdin_never_argv(tmp_path: Path) -> None:
    """The launcher gets the text on stdin; argv holds the verb, tty and backend only."""
    fake = tmp_path / "term-open"
    log = tmp_path / "argv.txt"
    fake.write_text(
        f'#!/bin/sh\necho "$@" > {log}\ncat >> {log}\necho \'{{"outcome": "delivered"}}\'\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    result = termopen.send_input(TTY, "ghostty", "secret words", cmd=str(fake))
    assert result.outcome == termopen.DELIVERED
    argv_line, stdin_text = log.read_text(encoding="utf-8").split("\n", 1)
    assert argv_line == f"input -j -T {TTY} -b ghostty"
    assert stdin_text == "secret words"


_RULE = "─" * 20


@pytest.mark.parametrize(
    ("prompt_line", "state"),
    [
        ("❯ \x1b[7mT\x1b[27m\x1b[2mry it\x1b[22m", "empty"),
        ("❯ hello\x1b[7m \x1b[0m", "text"),
        ("❯ \x1b[7mx\x1b[27m", "text"),  # one inverse character, no placeholder
    ],
)
def test_from_vt_tells_placeholder_from_draft(prompt_line: str, state: str) -> None:
    """The VT dump keeps faint/inverse, so the composer parser can classify it."""
    dump = "\x1b]10;rgb:ff/ff/ff\x07older line\r\n" + "\r\n".join(
        [_RULE, prompt_line, _RULE, "status", "", ""]
    )
    read = screenread.from_vt(dump, rows=24, cols=20)
    assert composer.parse_screen(read).state == state


def test_session_capabilities() -> None:
    """A Ghostty session with its recorded identity is attached and closable; input only
    with the draft read and the launcher (tp#3467 B9, consumed by decide)."""
    live: Any = SimpleNamespace(pid=PID, session_id=SID)
    row: Any = SimpleNamespace(term_backend="ghostty", term_pid=PID, term_tty=TTY)
    ps = {PID: PsRow(1, TTY.removeprefix("/dev/"), "S+", "claude")}
    caps = bridge_target.session_capabilities(
        live, row, (None, False), ps, draft_read=True, channel=True
    )
    assert caps == {"attached": True, "can_input": True, "can_close": True}
    off = bridge_target.session_capabilities(
        live, row, (None, False), ps, draft_read=False, channel=True
    )
    assert off == {"attached": True, "can_input": False, "can_close": True}
    moved: Any = SimpleNamespace(term_backend="ghostty", term_pid=PID, term_tty="/dev/ttys999")
    assert not any(
        bridge_target.session_capabilities(
            live, moved, (None, False), ps, draft_read=True, channel=True
        ).values()
    )
    iterm = bridge_target.session_capabilities(
        live, None, ("w0t0p0:X", True), ps, draft_read=False, channel=False
    )
    assert all(iterm.values())


@pytest.mark.parametrize(
    ("app", "channel", "want"),
    [
        ("ghostty", True, ("ghostty", TTY, "")),
        ("terminal", True, ("", "", "Terminal.app")),
        ("ghostty", False, ("", "", "term_open_cmd")),
        ("iterm", True, ("", "", "no iTerm tab, tmux pane or Ghostty tab")),
    ],
)
def test_tty_input_target_names_only_a_ghostty_tab(
    monkeypatch: pytest.MonkeyPatch, app: str, channel: bool, want: tuple[str, str, str]
) -> None:
    """switch-now, the Codex /switch and the tab closes type into / close a Ghostty tab by
    tty (tp#3467 B9); Terminal.app, a missing launcher and an id-less iTerm tab refuse."""
    monkeypatch.setattr(terminal, "hosting_backend", lambda _pid, _t: app)
    monkeypatch.setattr(terminal, "pid_tty", lambda _pid, _t: TTY)
    monkeypatch.setattr(termopen, "available", lambda *_a: channel)
    backend, tty, reason = terminal.tty_input_target(PID, {})
    assert (backend, tty) == want[:2]
    assert want[2] in reason and bool(reason) == bool(want[2])
