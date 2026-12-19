"""Codex ``/switch``: ``codex-switch-now`` quits, ports and types the trampoline."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from codexswitchstub import (
    _LINE,
    _QUIT,
    META,
    RELATIVE,
    THREAD,
    USER,
    _FakeTerminal,
    _fast,
    _limits,
    _now_args,
    _record,
    _table,
    _write,
)

from command_center import codex_switch as cs
from command_center import termopen

pytestmark = pytest.mark.usefixtures("_records_under_tmp")


def test_run_switch_now_quits_ports_and_types_the_trampoline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(tmp_path)
    cs.write_record(record)
    cs.mark_pending(THREAD, record.token)
    _write(Path(record.source_home), [META, _limits(100, "x"), USER])
    Path(record.target_home).mkdir()
    fake = _FakeTerminal(_table())
    _fast(monkeypatch, fake)
    # Codex 0.179's app-server daemon still holds the source lock a while after /quit
    probes: list[str] = []

    def _held(home: Path, _thread: str) -> bool:
        probes.append(str(home))
        return str(home) == record.source_home and probes.count(record.source_home) < 4

    monkeypatch.setattr(cs, "writer_lock_held", _held)
    assert cs.run_switch_now(_now_args(record.token)) == 0
    assert probes.count(record.source_home) == 4
    assert fake.typed == ["/quit<no-return>", "", "ccc codex-switch-exec 0123456789abcdef"]
    assert (Path(record.target_home) / RELATIVE).is_file()
    assert cs.pending_token(THREAD) == ""


def test_run_switch_now_aborts_when_codex_ignores_quit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(tmp_path)
    cs.write_record(record)
    cs.mark_pending(THREAD, record.token)
    fake = _FakeTerminal(_table())
    fake.gone_after_quit = False
    _fast(monkeypatch, fake)
    assert cs.run_switch_now(_now_args(record.token)) == 1
    assert fake.typed == ["/quit<no-return>", ""]  # no signal, nothing else: Codex stays alive
    assert 300 in fake.table
    assert cs.pending_token(THREAD) == ""


def test_run_switch_now_falls_back_to_the_source_seat_after_a_failed_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(tmp_path)
    cs.write_record(record)
    _write(Path(record.source_home), [META, USER])
    _write(Path(record.target_home), [META, USER, USER])  # diverged: the target is ahead
    fake = _FakeTerminal(_table())
    _fast(monkeypatch, fake)
    assert cs.run_switch_now(_now_args(record.token)) == 1
    assert fake.typed == ["/quit<no-return>", "", "ccc codex-switch-exec 0123456789abcdef -S"]
    assert list((Path(record.target_home) / RELATIVE).parent.glob("*.switch-diverged-*"))


@pytest.mark.parametrize(
    ("fail", "rc", "typed"),
    [
        (None, 0, [_QUIT, "", _LINE]),  # delivered: unchanged
        ((0, termopen.UNCERTAIN), 1, [_QUIT]),  # /quit may sit in the composer: stop
        ((1, termopen.PARTIAL), 1, [_QUIT, ""]),  # the Return may have gone out: stop
        ((2, termopen.UNCERTAIN), 1, [_QUIT, "", _LINE]),  # never a second line
        ((2, termopen.REFUSED), 1, [_QUIT, "", _LINE, _LINE + " -S"]),  # source recovery
    ],
)
def test_run_switch_now_in_a_ghostty_tab_acts_on_each_delivery_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail: tuple[int, str] | None,
    rc: int,
    typed: list[str],
) -> None:
    """A Ghostty tab carrying a stale iTerm id is typed into by its tty; only a definite
    ``refused`` relaunch lets the source seat be typed, a ``partial`` / ``uncertain``
    batch stops with nothing more typed."""
    record = _record(tmp_path)
    cs.write_record(record)
    cs.mark_pending(THREAD, record.token)
    _write(Path(record.source_home), [META, _limits(100, "x"), USER])
    Path(record.target_home).mkdir()
    fake = _FakeTerminal(_table())
    fake.term_fail = fail
    _fast(monkeypatch, fake)
    monkeypatch.setattr("command_center.terminal.hosting_backend", lambda _p, _t: "ghostty")
    monkeypatch.setattr(
        "command_center.terminal.tty_input_target", lambda _p, _t: ("ghostty", "/dev/ttys006", "")
    )
    assert cs.run_switch_now(_now_args(record.token)) == rc
    assert not fake.typed and fake.term_typed == typed
    assert cs.pending_token(THREAD) == ""


def test_run_switch_now_refuses_an_unbound_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(tmp_path)
    cs.write_record(record)
    fake = _FakeTerminal(_table())
    _fast(monkeypatch, fake)
    args = _now_args(record.token)
    args.pid = 200  # tp, not codex
    assert cs.run_switch_now(args) == 1
    assert not fake.typed
    assert (
        cs.run_switch_now(
            SimpleNamespace(token="nope", pid=300, hook_pid=0, iterm="x", tmux_pane="")
        )
        == 1
    )
