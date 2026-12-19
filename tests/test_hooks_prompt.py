"""Hooks: subagent counters, the UserPromptSubmit intercepts and the peer-name title."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hooksstub import _set_cfg

from command_center import hooks, switch_intercept
from command_center.models import now_ms
from command_center.store import Store


@pytest.fixture(name="home")
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    return tmp_path


# --------------------------------------------------------------------------- #
# SubagentStart/SubagentStop — the in-process subagent counter switch-account reads
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("home")
def test_subagent_start_stop_counts_in_flight_subagents_and_floors_at_zero() -> None:
    """Each start increments, each stop decrements, and a stop without a start stays at 0.

    The counter is the only evidence of an IN-PROCESS Agent-tool subagent (no child
    process, and its transcript record can lag), so it must never drift: two parallel
    subagents read 2, and an extra SubagentStop (one whose start predates the column)
    must not push it negative and mask a real one.
    """
    payload = {"session_id": "s1", "cwd": "/repo"}
    store = Store()
    hooks.handle_subagent_start(payload)
    assert store.active_subagents("s1") == 1
    hooks.handle_subagent_start(payload)
    assert store.active_subagents("s1") == 2
    hooks.handle_subagent_stop(payload)
    assert store.active_subagents("s1") == 1
    hooks.handle_subagent_stop(payload)
    assert store.active_subagents("s1") == 0
    hooks.handle_subagent_stop(payload)  # unpaired stop
    assert store.active_subagents("s1") == 0


def test_subagent_start_records_parent_activity_and_logs_the_event(home: Path) -> None:
    """The parent's last_response_at advances and the event log names the start."""
    hooks.handle_subagent_start({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None and got.last_response_at > 0
    log = (home / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "subagent-start" in log


@pytest.mark.usefixtures("home")
def test_session_start_resets_a_stranded_subagent_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session that died mid-subagent never fired its stop — the new start clears it."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.bump_subagents("s1", 3)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    assert store.active_subagents("s1") == 0


@pytest.mark.usefixtures("home")
def test_session_end_resets_the_subagent_count() -> None:
    """The process is going: no subagent of it survives, so the counter cannot linger."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.bump_subagents("s1", 2)
    hooks.handle_session_end({"session_id": "s1", "cwd": "/repo"})
    assert store.active_subagents("s1") == 0


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("/aim ship X", "ship X"),
        ("/aim  'ship X' ", "ship X"),
        ('/aim "ship X"', "ship X"),
        ("/aim", ""),
        ("/aim-history", None),
        ("/aimless", None),
        ("please /aim x", None),
    ],
)
def test_aim_command_text(prompt: str, expected: str | None) -> None:
    assert hooks._aim_command_text(prompt) == expected


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_is_set_without_a_model_turn(capsys: pytest.CaptureFixture[str]) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    store.update_fields("s1", aim_prev=None, prompt_count=3)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "new aim" in out  # swallowed: no model turn
    got = Store().get("s1")
    assert got is not None and got.aim == "new aim" and got.prompt_count == 3
    # B4: the AIM is static — the next real prompt does not announce the change.
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "go on"})
    assert "changed this session's AIM" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("/cwork-to-cpriv-cache-write-hit", ("private", [])),
        ("/cpriv-to-cwork-cache-write-hit -f", ("work", ["-f"])),
        ('/cwork-to-cpriv-cache-write-hit -p "go on" ', ("private", ["-p", "go on"])),
        ("/cwork-to-cpriv-cache-write-hit\n-C", ("private", ["-C"])),
        ("/cwork-to-cpriv-cache-write-hit 'x", ("private", ["--invalid"])),
        ("/cwork-to-cpriv-cache-write-hitx", None),
        ("please /cwork-to-cpriv-cache-write-hit", None),
        # The old names are the handoff now (tp#1300), never the same-session switch …
        ("/cwork-to-cpriv", None),
        ("/cpriv-to-cwork -f", None),
        # … and the whole first token is matched: no prefix match either way.
        ("/cwork-to-cpriv-cache-write", None),
        ("/cwork-to-cpriv-cache-write-hit-x", None),
        ("/aim x", None),
    ],
)
def test_switch_command_args(prompt: str, expected: tuple[str, list[str]] | None) -> None:
    assert switch_intercept.switch_command_args(prompt) == expected


@pytest.mark.usefixtures("home")
def test_user_prompt_switch_runs_without_a_model_turn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        env = kw["env"]
        assert isinstance(env, dict)
        calls.append((cmd, env))
        return subprocess.CompletedProcess(cmd, 0, "relaunching now", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    hooks.handle_user_prompt(
        {"session_id": "s1", "cwd": "/repo", "prompt": "/cwork-to-cpriv-cache-write-hit -f"}
    )
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "relaunching now" in out
    assert len(calls) == 1
    cmd, env = calls[0]
    assert cmd[1:] == ["switch-account", "private", "-s", "s1", "-N", "-K", "-f"]
    assert env["CLAUDE_CODE_SESSION_ID"] == "s1"


@pytest.mark.usefixtures("home")
def test_user_prompt_switch_intercept_off_passes_through(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cfg(switch_intercept=False)
    Store().ensure("s1", cwd="/repo")
    capsys.readouterr()
    hooks.handle_user_prompt(
        {"session_id": "s1", "cwd": "/repo", "prompt": "/cpriv-to-cwork-cache-write-hit"}
    )
    assert '"decision"' not in capsys.readouterr().out


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_intercept_off_passes_through(capsys: pytest.CaptureFixture[str]) -> None:
    _set_cfg(aim_intercept=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    assert '"decision"' not in capsys.readouterr().out
    got = Store().get("s1")
    assert got is not None and got.aim == "old aim"


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_non_blocking_sets_and_asks_for_one_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cfg(aim_intercept_block=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    out = capsys.readouterr().out
    assert '"decision"' not in out and "additionalContext" in out and "new aim" in out
    got = Store().get("s1")
    assert got is not None and got.aim == "new aim" and not got.aim_prev


@pytest.mark.usefixtures("home")
def test_b5_env_aim_is_stamped_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """``CLAUDE_SESSION_AIM`` at session start is the launcher's AIM: stamped ``launch``."""
    monkeypatch.setenv("CLAUDE_SESSION_AIM", "launched aim")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    assert [(r.aim, r.set_by) for r in Store().list_aim_history("s1")] == [
        ("launched aim", "launch")
    ]


@pytest.mark.usefixtures("home")
def test_b5_aim_intercept_is_stamped_user(capsys: pytest.CaptureFixture[str]) -> None:
    """A typed ``/aim <text>`` is the user's AIM: stamped ``user``."""
    _set_cfg(aim_intercept_block=False)
    Store().ensure("s1", cwd="/repo")
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim typed aim"})
    capsys.readouterr()
    assert [(r.aim, r.set_by) for r in Store().list_aim_history("s1")] == [("typed aim", "user")]


_SUCCESSOR = "abcdef12-0000-4000-8000-000000000000"


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize(
    "prompt", ["go on", "/aim new aim", "/cwork-to-cpriv-cache-write-hit -f", "", "/aim"]
)
def test_user_prompt_on_a_handed_off_source_is_denied(
    prompt: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A handed-off source takes no prompt at all — not even `/switch` or `/aim`."""
    import subprocess

    def no_run(*_a: object, **_k: object) -> None:
        raise AssertionError("a handed-off source must not run the switch")

    monkeypatch.setattr(subprocess, "run", no_run)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    store.update_fields("s1", prompt_count=3)
    store.set_handoff_lineage("s1", _SUCCESSOR, 1_000)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": prompt})
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and '"decision": "block"' in out
    assert "handed off to session abcdef12" in out and "additionalContext" not in out
    got = Store().get("s1")
    assert got is not None and got.aim == "old aim" and got.prompt_count == 3  # no turn


@pytest.mark.usefixtures("home")
def test_user_prompt_on_a_normal_row_is_not_denied(capsys: pytest.CaptureFixture[str]) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", prompt_count=3)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "go on"})
    assert "handed off" not in capsys.readouterr().out
    got = Store().get("s1")
    assert got is not None and got.prompt_count == 4  # the normal turn ran


def test_stop_hook_identity_probe_is_impatient(monkeypatch: pytest.MonkeyPatch) -> None:
    """tp#1868 B5: the Stop hook never re-reads a table or retries a start stamp."""
    from command_center import terminal

    seen: list[bool] = []

    def _probe(pid: int, table: Any = None, *, patient: bool = True) -> terminal.Identity:
        del pid, table
        seen.append(patient)
        return terminal.Identity(terminal.IDENTITY_OK, start="Tue")

    monkeypatch.setattr(terminal, "probe_identity", _probe)
    assert hooks._own_identity("42") == "42:Tue"
    assert seen == [False]


# --------------------------------------------------------------------------- #
# tp#1989 B4: the peer name follows the AIM (hook `sessionTitle`, opt-in)
# --------------------------------------------------------------------------- #
def _live(
    sid: str = "s1", name: str | None = "repo-ab", *, kind: str = "interactive", alive: bool = True
) -> Any:
    from command_center.models import LiveSession

    return LiveSession(pid=1, session_id=sid, cwd="/repo", kind=kind, name=name, alive=alive)


def _registry(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> list[int]:
    """Stub the live registry; returns a call counter."""
    calls: list[int] = []

    def fake() -> list[Any]:
        calls.append(1)
        return list(entries)

    monkeypatch.setattr(hooks, "_live_sessions", fake)
    return calls


def _user_aim(aim: str, sid: str = "s1") -> Store:
    from command_center.models import AIM_SET_BY_USER

    store = Store()
    store.ensure(sid, cwd="/repo")
    store.set_aim(sid, aim, set_by=AIM_SET_BY_USER)
    store.update_fields(sid, aim_prev=None)
    return store


def _docs(out: str) -> list[dict[str, Any]]:
    import json

    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _prompt(prompt: str = "go on", **extra: Any) -> None:
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": prompt, **extra})


@pytest.fixture()
def peer_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``peer_name_from_aim`` on, in an isolated ``CLAUDE_HOME``, no staff binding."""
    from command_center import staffrole

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: None)
    _set_cfg(peer_name_from_aim=True)


@pytest.mark.usefixtures("home")
def test_peer_name_off_by_default_output_is_byte_identical(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    def boom() -> list[Any]:
        raise AssertionError("the registry is not read while the flag is off")

    monkeypatch.setattr(hooks, "_live_sessions", boom)
    _user_aim("decide relay information")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert capsys.readouterr().out == ""  # a quiet turn prints nothing, as before
    Store().update_fields("s1", aim="")  # no AIM → the nudge, in today's exact form
    Store().update_fields("s1", prompt_count=0)
    _prompt(session_title="repo-ab")
    out = capsys.readouterr().out
    context = _docs(out)[0]["hookSpecificOutput"]["additionalContext"]
    expected = {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}
    }
    assert out == json.dumps(expected) + "\n"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_on_quiet_turn_emits_only_the_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("decide relay information: tp#1989")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert _docs(capsys.readouterr().out) == [
        {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "sessionTitle": "decide relay information",
            }
        }
    ]


@pytest.mark.usefixtures("peer_on")
def test_peer_name_on_one_document_with_context_and_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    store = _user_aim("ship the thing")
    store.update_fields("s1", prompt="parked text", fire_at=now_ms() + 3_600_000)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1
    spec = docs[0]["hookSpecificOutput"]
    assert "parked text" in spec["additionalContext"] and spec["sessionTitle"] == "ship the thing"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_not_sent_when_it_equals_the_session_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _registry(monkeypatch, _live(name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing")
    assert capsys.readouterr().out == ""
    assert not calls  # the equal-title check needs no registry read


@pytest.mark.usefixtures("peer_on")
def test_peer_name_without_session_title_compares_the_registry_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt()
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("peer_on")
def test_peer_name_manual_canonical_name_wins(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    store = _user_aim("ship the thing")
    store.update_fields("s1", canonical_name="my name", canonical_name_origin="manual")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"] == "my name"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_skips_staff_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import staffrole

    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: "ops")
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.parametrize("entries", [[_live(kind="bg")], [], [_live(sid="other")]])
@pytest.mark.usefixtures("peer_on")
def test_peer_name_skips_background_and_unregistered_sessions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[Any],
) -> None:
    _registry(monkeypatch, *entries)
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_skipped_inside_ccc_internal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CCC_INTERNAL", "1")
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.parametrize("aim", ["tp#1989", ""])
@pytest.mark.usefixtures("peer_on")
def test_peer_name_none_for_an_ids_only_or_empty_aim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], aim: str
) -> None:
    _registry(monkeypatch, _live())
    Store().ensure("s1", cwd="/repo")
    if aim:
        _user_aim(aim)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_is_clipped_at_a_word_boundary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("decide relay information and a lot more words that go on and on")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "decide relay information and a lot more"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_dedupes_against_other_live_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(
        monkeypatch,
        _live(),
        _live(sid="a", name="Ship The Thing"),
        _live(sid="b", name="ship the thing 2"),
        _live(sid="c", name="ship the thing 3", alive=False),  # a dead entry holds nothing
    )
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "ship the thing 3"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_suffixed_name_is_kept_while_the_other_holds_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing 2"), _live(sid="a", name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing 2")
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("peer_on")
def test_peer_name_unsuffixed_once_the_other_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing 2"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing 2")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "ship the thing"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_blocked_aim_carries_no_title_next_prompt_does(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("old aim")
    capsys.readouterr()
    _prompt("/aim new aim words", session_title="old aim")
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "sessionTitle" not in out
    _prompt(session_title="old aim")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "new aim words"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_non_blocking_aim_carries_the_new_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_cfg(aim_intercept_block=False)
    _registry(monkeypatch, _live())
    _user_aim("old aim")
    capsys.readouterr()
    _prompt("/aim new aim words: tp#7", session_title="old aim")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1
    spec = docs[0]["hookSpecificOutput"]
    assert "new aim words" in spec["additionalContext"]
    assert spec["sessionTitle"] == "new aim words"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_never_on_session_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "additionalContext" in out and "sessionTitle" not in out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_registry_error_fails_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    def boom() -> list[Any]:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(hooks, "_live_sessions", boom)
    store = _user_aim("ship the thing")
    store.update_fields("s1", prompt="parked text", fire_at=now_ms() + 3_600_000)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1 and "sessionTitle" not in docs[0]["hookSpecificOutput"]


# ---- tp#1990: resuming a row whose dead tab was released ---------------------------------
_DEAD_TAB = "w0t1p0:11111111-0000-4000-8000-000000000001"


_NEW_TAB = "w0t5p0:66666666-0000-4000-8000-000000000006"


def _parked_on_dead_tab(store: Store, sid: str) -> None:
    store.ensure(sid, cwd="/repo")
    store.conn.execute(
        "UPDATE sessions SET iterm_session_id = ?, last_seen_pid = 4000001, status = 'parked', "
        "title_written = 'dead tab title', title_written_at = 123 WHERE session_id = ?",
        (_DEAD_TAB, sid),
    )
    store.conn.commit()


def _capture_title_writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict, dict]]:
    from command_center import tabsymbol

    writes: list[tuple[dict, dict]] = []

    def _record(plain: dict, cas: dict, *_a: object, **_k: object) -> dict[str, str]:
        writes.append((dict(plain), dict(cas)))
        return {}

    monkeypatch.setattr(tabsymbol, "_write_titles", _record)
    return writes


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize("released", [True, False])
def test_session_start_on_a_released_row_restamps_and_writes_unconditionally(
    monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    monkeypatch.setattr("command_center.store.pid_alive", lambda _pid: False)
    store = Store()
    _parked_on_dead_tab(store, "s1")
    if released:
        assert store.release_tab("s1", _DEAD_TAB, 4000001) is True
    writes = _capture_title_writes(monkeypatch)
    monkeypatch.setenv("ITERM_SESSION_ID", _NEW_TAB)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo", "source": "resume"})
    got = Store().get("s1")
    assert got is not None and got.iterm_session_id == _NEW_TAB  # re-stamped
    assert len(writes) == 1
    plain, cas = writes[0]
    if released:  # no CAS against the dead tab's title: the first write is unconditional
        assert _NEW_TAB in plain and not cas
    else:  # without the release the dead tab's title would gate the new tab's first write
        assert not plain and cas[_NEW_TAB][0] == "dead tab title"
