"""Shared stubs of the ``test_codex_switch*.py`` modules (seats, records, rollouts, terminal)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from command_center import codex_switch as cs
from command_center import termopen
from command_center.snapshot import PsRow

THREAD = "01a0909f-4ece-7900-a64f-2f29d0cf53ea"


RELATIVE = Path("sessions/2026/09/11") / f"rollout-2026-09-11T15-19-14-{THREAD}.jsonl"


@pytest.fixture
def _records_under_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cs, "record_dir", lambda: _mk(tmp_path / "records"))
    monkeypatch.setattr(cs, "_log", lambda *_: None)


def _mk(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _three(tmp_path: Path) -> list[cs.Seat]:
    return [
        cs.Seat("default", tmp_path / ".codex"),
        cs.Seat("private", tmp_path / ".codex-private"),
        cs.Seat("de", tmp_path / ".codex-de"),
    ]


def _table() -> dict[int, PsRow]:
    return {
        1: PsRow(ppid=0, tty="", stat="Ss", command="/sbin/launchd"),
        100: PsRow(ppid=1, tty="ttys006", stat="Ss", command="-zsh"),
        200: PsRow(
            ppid=100, tty="ttys006", stat="S+", command="python3 tp.py open 210 -H -e codex"
        ),
        300: PsRow(ppid=200, tty="ttys006", stat="S+", command="codex -C /repo -c x=y prompt"),
        350: PsRow(ppid=300, tty="ttys006", stat="S", command="/x/bin/codex-code-mode-host"),
        400: PsRow(ppid=300, tty="ttys006", stat="S", command="python3 hooks/codex-switch-hook.py"),
        500: PsRow(ppid=400, tty="ttys006", stat="S", command="ccc codex-switch"),
    }


def _record(tmp_path: Path, **overrides: object) -> cs.LaunchRecord:
    fields: dict[str, object] = {
        "token": "0123456789abcdef",
        "thread_id": THREAD,
        "exe": "/Users/a/.local/bin/codex",
        "options": ["-C", "/repo", "-c", 'default_permissions="hardened-review"'],
        "env": {"AI_PUSH_LOCAL_ONLY": "1"},
        "source_home": str(tmp_path / ".codex"),
        "target_home": str(tmp_path / ".codex-de"),
        "source_label": "default",
        "target_label": "de",
        "transcript": str(RELATIVE),
        "created": 1,
    }
    fields.update(overrides)
    return cs.LaunchRecord(**fields)  # type: ignore[arg-type]


META = json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n"


USER = json.dumps({"type": "response_item", "payload": {"role": "user", "content": "hi"}}) + "\n"


def _limits(percent: int, reached: str | None = None) -> str:
    return (
        json.dumps(
            {
                "timestamp": "2026-09-11T13:29:03Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 5}},
                    "rate_limits": {
                        "primary": {"used_percent": percent},
                        "rate_limit_reached_type": reached,
                    },
                },
            }
        )
        + "\n"
    )


def _write(home: Path, lines: list[str]) -> Path:
    path = home / RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _fake_procargs(pids: dict[int, tuple[str, list[str], dict[str, str]]]):
    def _procargs(pid: int) -> tuple[str, list[str], dict[str, str]]:
        if pid not in pids:
            raise OSError(3, "No such process")
        return pids[pid]

    return _procargs


def _hook(tmp_path: Path, prompt: str = " /switch") -> cs.HookInput:
    return cs.HookInput(
        session_id=THREAD,
        transcript_path=str(tmp_path / ".codex" / RELATIVE),
        cwd="/repo",
        prompt=prompt,
    )


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ranked: list[str]) -> None:
    seats = _three(tmp_path)
    for seat in seats:
        seat.home.mkdir(exist_ok=True)
        (seat.home / "auth.json").write_text("{}", encoding="utf-8")
    _write(seats[0].home, [META, USER])
    monkeypatch.setattr(cs, "seats", lambda: seats)
    monkeypatch.setattr(
        cs, "seat_aliases", lambda entries=None: {"work": "default", "gl": "private"}
    )
    monkeypatch.setattr(cs, "ranked_labels", lambda: (ranked, ""))
    monkeypatch.setattr(cs, "seat_email", lambda seat: "")
    monkeypatch.setattr(
        cs,
        "procargs",
        _fake_procargs(
            {
                300: (
                    "/Users/a/.local/bin/codex",
                    ["codex", "-m", "gpt-5.6-sol", "a prompt"],
                    {
                        "AI_PUSH_LOCAL_ONLY": "1",
                        "CODEX_HOME": str(tmp_path / ".codex"),
                        "PATH": "/bin",
                    },
                ),
                100: ("/bin/zsh", ["-zsh"], {"PATH": "/bin"}),
            }
        ),
    )


class _FakeTerminal:
    """The slice of ``terminal`` the relauncher touches, scripted per test."""

    def __init__(self, table: dict[int, PsRow]) -> None:
        self.table = table
        self.typed: list[str] = []
        self.gone_after_quit = True
        #: A Ghostty tab's batches (``term_type_line``) and the scripted non-delivered
        #: outcome of one of them: ``(batch index, outcome)``.
        self.term_typed: list[str] = []
        self.term_fail: tuple[int, str] | None = None

    def ps_table(self) -> dict[int, PsRow]:
        return dict(self.table)

    def iterm_session_tty(self, _iterm: str) -> str:
        return "/dev/ttys006"

    def pid_tty(self, pid: int, table: dict[int, PsRow]) -> str:
        return "/dev/ttys006" if pid in table else ""

    def pid_start(self, _pid: int) -> str:
        return "start"

    def type_into_iterm_session(self, _iterm: str, text: str, *, newline: bool = True) -> bool:
        self.typed.append(text if newline else text + "<no-return>")
        if text == "" and self.typed[-2:-1] == ["/quit<no-return>"] and self.gone_after_quit:
            for pid in (300, 350, 400, 500, 200):
                self.table.pop(pid, None)
            self.table[100] = PsRow(ppid=1, tty="ttys006", stat="Ss+", command="-zsh")
        return True

    def tmux_send_keys(self, _pane: str, text: str, *, newline: bool = True) -> bool:
        self.typed.append(text if newline else text + "<no-return>")
        return True

    def term_type_line(
        self, _backend: str, _tty: str, text: str, *, newline: bool = True
    ) -> termopen.DriveResult:
        index = len(self.term_typed)
        self.term_typed.append(text if newline else text + "<no-return>")
        # pylint: disable=unsubscriptable-object
        fail = self.term_fail
        if fail is not None and fail[0] == index:
            return termopen.DriveResult(fail[1], "scripted")
        if text == "" and self.term_typed[-2:-1] == ["/quit<no-return>"]:
            for pid in (300, 350, 400, 500, 200):
                self.table.pop(pid, None)
            self.table[100] = PsRow(ppid=1, tty="ttys006", stat="Ss+", command="-zsh")
        return termopen.DriveResult(termopen.DELIVERED)

    def tmux_pane_info(self, _pane: str) -> tuple[int, str] | None:
        return None

    def pid_descends_from(self, *_: object) -> bool:
        return True


def _fast(monkeypatch: pytest.MonkeyPatch, fake: _FakeTerminal) -> None:
    monkeypatch.setattr("command_center.terminal.ps_table", fake.ps_table)
    monkeypatch.setattr("command_center.terminal.iterm_session_tty", fake.iterm_session_tty)
    monkeypatch.setattr("command_center.terminal.pid_tty", fake.pid_tty)
    monkeypatch.setattr("command_center.terminal.pid_start", fake.pid_start)
    monkeypatch.setattr(
        "command_center.terminal.type_into_iterm_session", fake.type_into_iterm_session
    )
    monkeypatch.setattr("command_center.terminal.tmux_send_keys", fake.tmux_send_keys)
    monkeypatch.setattr("command_center.terminal.term_type_line", fake.term_type_line)
    monkeypatch.setattr("command_center.terminal.tmux_pane_info", fake.tmux_pane_info)
    monkeypatch.setattr("command_center.terminal.pid_descends_from", fake.pid_descends_from)
    monkeypatch.setattr(cs, "_pid_gone", lambda pid: pid not in fake.table)
    monkeypatch.setattr(cs, "READY_SETTLE_SEC", 0.0)
    monkeypatch.setattr(cs, "QUIT_WAIT_SEC", 0.3)
    monkeypatch.setattr(cs, "LOCK_RELEASE_WAIT_SEC", 0.3)
    monkeypatch.setattr(cs, "READY_WAIT_SEC", 0.3)
    monkeypatch.setattr(cs, "HOOK_EXIT_WAIT_SEC", 0.3)
    monkeypatch.setattr(cs, "POLL_SEC", 0.01)
    monkeypatch.setattr(cs.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cs.config, "load_config", lambda: SimpleNamespace(notify=[]))


def _now_args(token: str) -> SimpleNamespace:
    return SimpleNamespace(token=token, pid=300, hook_pid=0, iterm="w1t6p0:ABC", tmux_pane="")


_QUIT, _LINE = "/quit<no-return>", "ccc codex-switch-exec 0123456789abcdef"


def _configure_rota(tmp_path: Path, entry: str, me: str = "bob") -> None:
    """Register the three fixture seats with ccc AND put one of them on a rota.

    Written into the real ``config.toml`` (under the autouse tmp ``CLAUDE_HOME``) so
    these two tests run against the REAL seat oracle rather than a patched ranking —
    the whole point is that ``/switch`` inherits the rota without knowing about it.
    """
    from command_center import config as _config

    home = _config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        f'codex_home_private = "{tmp_path / ".codex-private"}"\n'
        f'codex_homes_extra = ["de={tmp_path / ".codex-de"}"]\n'
        f'codex_seat_rota = ["{entry}"]\n'
        f'codex_seat_rota_me = "{me}"\n',
        encoding="utf-8",
    )
    _config.invalidate_config_cache()


def _rota_entry(label: str, names: str) -> str:
    """A rota entry whose CURRENT week belongs to the first name (live clock, any day)."""
    import datetime as _dt
    import zoneinfo as _zi

    today = _dt.datetime.now(_zi.ZoneInfo("Europe/Zurich")).date()
    monday = today - _dt.timedelta(days=today.weekday())
    return f"{label}={monday.isoformat()}@Europe/Zurich:{names}"
