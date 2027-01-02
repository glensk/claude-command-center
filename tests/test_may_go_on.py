"""Who may go on, and on which account: a large cold session is never resumed by a program."""

from __future__ import annotations

import argparse
import json
import os
import pty
import select
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from command_center import (
    accounts,
    cli,
    cold_gate,
    config,
    continue_session,
    limitswitch,
    may_go_on,
    quota,
    terminal,
)
from command_center.adapters.claude import ClaudeAdapter
from command_center.livestatus import project_slug
from command_center.models import LiveSession
from command_center.store import Store

SID = "bbbbbbbb-1111-4222-8333-944455556666"
OTHER = {"private": "work", "work": "private"}


def _answer(tokens: int | None, **row: Any) -> str:
    usage = {"input_tokens": 2, "cache_read_input_tokens": (tokens or 0) - 2}
    message = {"model": "m", **({"usage": usage} if tokens is not None else {})}
    return json.dumps({"type": "assistant", "message": message, **row}) + "\n"


@pytest.fixture(name="two")
def _two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two accounts with one tree of transcripts, a gate that answers as told, no key."""
    homes = {name: tmp_path / name for name in OTHER}
    (homes["private"] / "projects").mkdir(parents=True)
    homes["work"].mkdir()
    (homes["work"] / "projects").symlink_to(homes["private"] / "projects")
    monkeypatch.setenv("CLAUDE_HOME", str(homes["private"]))
    monkeypatch.setenv("CCC_INTERNAL", "1")
    monkeypatch.setattr(config, "claude_config_dirs", lambda: dict(homes))
    repo = tmp_path / "repo"
    repo.mkdir()
    path = homes["private"] / "projects" / project_slug(str(repo)) / f"{SID}.jsonl"
    path.parent.mkdir()
    state: dict[str, Any] = {
        "homes": homes, "repo": repo, "path": path, "gate": cold_gate.COLD, "asked": [],
        "full": set(), "proof": False, "lines": [],
    }  # fmt: skip

    def ask(_sid: str, home: str, **_more: Any) -> cold_gate.Answer:
        state["asked"].append(Path(home).name)
        return cold_gate.Answer(state["gate"])

    def wanted(_sid: str, _form: str, line: str) -> bool:
        state["lines"].append(line)
        return bool(state["proof"])

    monkeypatch.setattr(cold_gate, "ask", ask)
    monkeypatch.setattr(may_go_on, "wanted", wanted)
    monkeypatch.setattr(
        quota,
        "judge_accounts",
        lambda labels, _now: {x: (x in state["full"], x not in state["full"]) for x in labels},
    )
    monkeypatch.setattr(cli, "_start_job_trust_refusal", lambda *_a, **_k: "")
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    return state


@pytest.mark.parametrize("target", ["private", "work"])
@pytest.mark.parametrize(
    ("tokens", "gate", "says"),
    [
        (99_999, cold_gate.COLD, "go"),
        (100_000, cold_gate.NO_ANSWER, "go"),
        (100_001, cold_gate.COLD, "cold"),
        (100_001, cold_gate.START, "go"),
        (100_001, cold_gate.OFFLINE, "no-answer"),
        (None, cold_gate.START, "go"),
        (None, cold_gate.COLD, "unmeasured"),
        (None, cold_gate.NO_ANSWER, "no-answer"),
    ],
)
def test_size_and_warmth(
    two: dict[str, Any], target: str, tokens: int | None, gate: str, says: str
) -> None:
    """Regression: a cold session of 150k was resumed, or a small one held."""
    later = '{"type": "user"}\n' + _answer(5, isSidechain=True) + _answer(5, isApiErrorMessage=True)
    two["path"].write_text(_answer(7) + _answer(tokens) + later)
    two["gate"] = gate
    assert may_go_on.may_go_on(SID, str(two["homes"][target]), two["path"]).says == says
    asked = tokens is None or tokens > may_go_on.SMALL_TOKENS
    assert two["asked"] == ([target] if asked else [])


def _start(two: dict[str, Any], monkeypatch: pytest.MonkeyPatch, home: str, **args: Any) -> Any:
    """Start the job; the account folder it ran under, or the exit code."""
    with Store() as store:
        store.create_draft(SID, str(two["repo"]), "aim", prompt="p")
        store.update_fields(SID, config_dir=str(two["homes"][home]))

    monkeypatch.setattr(cli, "_exec_in", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_notify_switch", lambda _m: None)
    seen: list[str] = []
    monkeypatch.setattr(accounts, "pin_environ", lambda home, *_a, **_k: seen.append(home))
    code = cli.cmd_start_job(argparse.Namespace(session_id=SID, **args))
    return Path(seen[0]).name if seen else code


@pytest.mark.parametrize(
    ("home", "full", "proof", "lands"),
    [
        ("work", (), False, "work"),
        ("work", ("work",), False, "private"),
        ("private", ("private",), False, "work"),
        ("work", ("work",), True, "work"),
        ("work", ("work", "private"), False, "work"),
    ],
)
def test_a_queued_job_whose_account_is_full_by_now(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    home: str, full: tuple[str, ...], proof: bool, lands: str,
) -> None:  # fmt: skip
    """Regression: a job that waited started on the account that was full meanwhile."""
    two.update(full=set(full), proof=proof)
    assert _start(two, monkeypatch, home) == lands
    assert two["asked"] == []  # a session without a transcript is never asked about


@pytest.mark.parametrize(
    ("tokens", "proof", "lands"),
    [(150_000, False, 1), (150_000, True, "work"), (50_000, False, "work")],
)
def test_a_job_that_would_resume_a_large_cold_session(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    tokens: int, proof: bool, lands: Any,
) -> None:  # fmt: skip
    """Regression: a saved job woke the large session it once was; the job stays and the way
    to go on is shown."""
    two["path"].write_text(_answer(tokens))
    two["proof"] = proof
    assert _start(two, monkeypatch, "work") == lands
    if lands == 1:
        assert f"ccc resume {SID}" in capsys.readouterr().err
        with Store() as store:
            row = store.get(SID)
        assert row is not None and row.draft


def test_an_account_that_a_program_names_yields(two: dict[str, Any]) -> None:
    """Regression: `quota -n -A` kept a full account although another had room, or a later
    call with the same file was refused."""
    now = int(time.time())
    rows = {
        name: quota.ProviderQuota(
            id=f"claude:{name}", kind="claude", state=quota.AVAILABLE, reason="", source="test",
            windows={"seven_day": quota.WindowState("seven_day", pct, now + 9000, False, now)},
        )
        for name, pct in (("private", 10.0), ("work", 61.0))
    }  # fmt: skip
    for limit, account in ((60.0, "private"), (62.0, "work")):
        doc = quota.pick_account(
            "private", rows, now=now, override="work", threshold_pct=limit, windows=["seven_day"]
        )
        assert (doc["account"], doc["asked"]) == (account, "work")
    assert two["full"] == set()


def test_a_stored_handoff_for_a_full_account_waits(
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a stored handoff was moved, or started on an account that is full by now."""
    go = cold_gate.Answer(cold_gate.START)
    monkeypatch.setattr(continue_session, "source_may_start", lambda _t: go)
    monkeypatch.setattr(continue_session, "start_line_text", lambda _s, _t: "LINE")
    plan = argparse.Namespace(target_label="work", target_session=SID)
    store: Any = argparse.Namespace(transfers_of=lambda _sid: [plan])
    assert continue_session.successor_hold(store, SID) == ""
    two["full"] = {"work"}
    held = continue_session.successor_hold(store, SID)
    assert held.startswith("held: account work is full") and held.endswith("LINE")


@pytest.mark.parametrize(("code", "state"), [(0, "dispatched"), (2, "refused"), (75, "claimed")])
def test_a_cold_session_at_its_limit_goes_on_in_a_new_one(
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int, state: str
) -> None:
    """Regression: 150k were read again on the other account, or a start that may be on its
    way was asked for twice."""
    script = tmp_path / "cc-relay.py"
    log = tmp_path / "log"
    script.write_text(
        "import os, sys\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]))\n"
        f"open({str(log)!r}, 'a').write(os.environ.get('CLAUDECODE', ''))\n"
        f"sys.exit({code})\n"
    )
    monkeypatch.setattr(may_go_on, "relay_script", lambda: script)
    monkeypatch.setenv("CLAUDECODE", "1")
    told: list[str] = []
    monkeypatch.setattr(limitswitch.notify, "notify", lambda _t, text, _c: told.append(text))
    with Store() as store:
        store.ensure(SID, cwd=str(two["repo"]))
    plan = limitswitch.Decision(True, "", "work", str(two["homes"]["work"]))
    cold = may_go_on.Seen(may_go_on.COLD, 150_000)
    assert limitswitch._new_session(SID, plan, cold)[0] is (code == 0)  # pylint: disable=protected-access
    assert log.read_text() == f"-R {SID} -t work"
    with Store() as store:
        row = store.get(SID)
    assert row is not None and row.limit_switch_state == state
    assert len(told) == (code != 0)


def test_a_click_counts_once_and_only_for_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: an old, foreign or used mark woke a large cold session."""
    marks = tmp_path / "marks"
    marks.mkdir()
    monkeypatch.setattr(may_go_on, "_marks", lambda: marks)
    monkeypatch.setattr(may_go_on, "_key", lambda _line: False)
    now = may_go_on.now_ms()

    def mark(mode: int = 0o600, **more: Any) -> bool:
        path = marks / f"{SID}.start-job"
        doc = {"version": 1, "session": SID, "form": "start-job", "at": now, **more}
        path.write_text(json.dumps(doc))
        path.chmod(mode)
        return may_go_on.wanted(SID, "start-job", "line")

    assert mark() and not may_go_on.wanted(SID, "start-job", "line")
    assert not mark(at=now - may_go_on.MARK_MS - 60_000) and not mark(at=now + 60_000)
    assert not mark(session="x") and not mark(mode=0o644) and not list(marks.iterdir())


def _until(master: int, word: bytes) -> bytes:
    """Read the terminal until *word* or its end, 20 s at most."""
    shown, end = b"", time.monotonic() + 20
    while word not in shown and time.monotonic() < end:
        if select.select([master], [], [], 0.2)[0]:
            try:
                more = os.read(master, 1024)
            except OSError:  # the end of it on Linux
                break
            if not more:
                break
            shown += more
    return shown


@pytest.mark.parametrize(
    ("before", "after", "proof"),
    [(b"", b"y", True), (b"", b"n", False), (b"", b"", False), (b"y", b"", False)],
)
def test_a_terminal_alone_is_no_proof(before: bytes, after: bytes, proof: bool) -> None:
    """Regression: a program on a real terminal, or a key typed before, counted as a person."""
    go, told = os.pipe()
    pid, master = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        try:
            signal.alarm(20)
            os.read(go, 1)
            may_go_on.KEY_SEC = 20.0 if after else 0.5
            os._exit(0 if may_go_on._key("line") else 1)  # pylint: disable=protected-access
        finally:
            os._exit(3)
    try:
        os.write(master, before)
        os.write(told, b"1")
        shown = _until(master, b"within")
        os.write(master, after)
        _until(master, b"never said")  # what is written is read, so that the child can end
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    finally:
        for fd in (master, go, told):
            os.close(fd)
    assert b"within" in shown and code == (0 if proof else 1)


@pytest.mark.parametrize(
    ("tokens", "terminal_here", "proof", "opened"),
    [
        (150_000, False, False, [f"ccc resume-job {SID} && exit"]),
        (150_000, True, False, []),
        (150_000, True, True, ["resumed"]),
        (50_000, False, False, ["resumed"]),
    ],
)
def test_a_click_without_a_terminal_gets_a_tab_that_asks(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    tokens: int, terminal_here: bool, proof: bool, opened: list[str],
) -> None:  # fmt: skip
    """Regression: a click on a large cold session did nothing that anybody could see, or a
    tab asked for a tab without end."""
    two["path"].write_text(_answer(tokens))
    two["proof"] = proof
    with Store() as store:
        store.ensure(SID, cwd=str(two["repo"]))
        store.update_fields(SID, config_dir=str(two["homes"]["private"]))
    seen: list[str] = []
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr(cli, "has_terminal", lambda: terminal_here)
    monkeypatch.setattr(terminal, "_launcher_mode", lambda: terminal.BACKEND_ITERM)

    def opened_tab(line: str, **_k: Any) -> str:
        seen.append(line)
        return "tab"

    def resumed(*_a: Any, **_k: Any) -> bool:
        seen.append("resumed")
        return True

    monkeypatch.setattr(terminal, "_open_tab", opened_tab)
    monkeypatch.setattr(terminal, "resume_session_in_new_tab", resumed)
    monkeypatch.setattr(terminal, "resume_in_new_tab", resumed)
    assert cli.cmd_resume_job(argparse.Namespace(session_id=SID)) == (opened != ["resumed"])
    assert seen == opened
    if opened != ["resumed"]:
        assert f"ccc resume {SID}" in capsys.readouterr().err
    if not terminal_here:  # `resume` by a program: no question, no large cold session
        seen.clear()
        assert cli.cmd_resume(argparse.Namespace(session_id=SID)) == (tokens > 100_000)
        assert seen == (["resumed"] if tokens <= 100_000 else [])


@pytest.mark.parametrize(("tokens", "goes"), [(150_000, "new"), (50_000, "on")])
def test_the_whole_way_of_a_limit(
    two: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tokens: int, goes: str
) -> None:
    """Regression: a limit moved a cold session of 150k to the other account, started a small
    one anew, or did either twice."""
    halt = {
        "type": "assistant", "uuid": "halt-1", "timestamp": "2026-09-09T13:30:48.440Z",
        "isApiErrorMessage": True,
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "You've hit your session limit"}],
        },
    }  # fmt: skip
    two["path"].write_text(_answer(tokens) + json.dumps(halt) + "\n")
    live = LiveSession(
        7, SID, str(two["repo"]), alive=True, config_dir=str(two["homes"]["private"])
    )
    cfg = config.Config()
    cfg.auto_switch_on_limit = True
    did: list[str] = []
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(ClaudeAdapter, "discover", lambda _self: [live])
    monkeypatch.setattr(limitswitch, "_quota_rank", lambda *_a: (True, 5.0))
    monkeypatch.setattr(limitswitch, "record_source_block", lambda *_a, **_k: None)

    def anew(_sid: str, label: str) -> tuple[str, str]:
        did.append(f"new {label}")
        return "dispatched", ""

    def onward(args: argparse.Namespace) -> int:
        did.append(f"on {args.label}")
        return 0

    monkeypatch.setattr(limitswitch, "_relay", anew)
    monkeypatch.setattr(cli, "cmd_switch_account", onward)
    assert limitswitch.run(SID, str(two["repo"]))[0]
    limitswitch.run(SID, str(two["repo"]))
    assert did == [f"{goes} work"]
    assert two["asked"] == (["work"] if tokens > 100_000 else [])
