"""Codex runner: process-group timeouts, network trouble, exit codes and the runs view."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import SeatFixture, make_three_seats
from runnerstub import _envelope, _fake_codex_path, _fake_exec, _run_ns, _watch_heartbeat

from command_center import codex_in_claude as cic

pytestmark = pytest.mark.usefixtures("runner_known_model")


# ── process-group hygiene ─────────────────────────────────────────────────────────
def _sentinel_env(three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the fake's grandchild at a sentinel path and return it."""
    sentinel = three_seats.home / "grandchild.touched"
    monkeypatch.setenv("FAKE_CODEX_SENTINEL", str(sentinel))
    return sentinel


def _group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.slow
def test_runner_timeout_kills_whole_process_group(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wall timeout sweeps codex's GROUP — the grandchild never gets to touch anything."""
    sentinel = _sentinel_env(three_seats, monkeypatch)
    three_seats.scenarios(private="hang_with_grandchild")
    started = time.monotonic()
    assert cic.cmd_run(_run_ns(three_seats, timeout=2)) == cic.EX_TIMEOUT
    assert time.monotonic() - started < 15
    assert _envelope(capsys)["error"]["kind"] == "timeout"
    pgid = three_seats.calls()[0]["pgid"]
    # The grandchild shares codex's group: once the group is gone it can never touch
    # the sentinel, so there is no need to sit out its 8 s fuse.
    assert _eventually(lambda: _group_gone(pgid), 9)
    assert not sentinel.exists()


@pytest.mark.slow
def test_runner_stall_kills_whole_process_group(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Same sweep on the idle watchdog: silence is a kill, not a leak."""
    sentinel = _sentinel_env(three_seats, monkeypatch)
    three_seats.scenarios(private="stall_with_grandchild")
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=2)) == cic.EX_TIMEOUT
    assert _envelope(capsys)["error"]["kind"] == "stalled"
    pgid = three_seats.calls()[0]["pgid"]
    # The grandchild shares codex's group: once the group is gone it can never touch
    # the sentinel, so there is no need to sit out its 8 s fuse.
    assert _eventually(lambda: _group_gone(pgid), 9)
    assert not sentinel.exists()


@pytest.mark.slow
def test_leader_exit_still_sweeps_the_group(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex may exit 0 having forked a background child — the sweep still gets it.

    This is the regression the old guard missed entirely: it returned as soon as
    ``proc.poll()`` was non-None, so a descendant of an early-exiting codex survived.
    """
    sentinel = _sentinel_env(three_seats, monkeypatch)
    three_seats.scenarios(private="leader_exits_leaving_grandchild")
    assert cic.cmd_run(_run_ns(three_seats, json=False)) == cic.EX_OK
    pgid = three_seats.calls()[0]["pgid"]
    deadline = time.monotonic() + 3
    while not _group_gone(pgid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert _group_gone(pgid)  # the grandchild with it: no need to sit out its fuse
    assert not sentinel.exists()


@pytest.mark.slow
def test_heartbeat_carries_codex_pgid(three_seats: SeatFixture, tmp_path: Path) -> None:
    """The heartbeat publishes the runner pid AND codex's pgid (the last-resort kill)."""
    heartbeat = tmp_path / "hb.json"
    seen: list[dict] = []
    fake, env = _fake_exec(three_seats, "hang")

    def watch() -> None:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if heartbeat.exists():
                try:
                    seen.append(json.loads(heartbeat.read_text(encoding="utf-8")))
                    return
                except (OSError, ValueError):
                    pass
            time.sleep(0.1)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    with pytest.raises(subprocess.TimeoutExpired):
        cic._exec_codex(  # noqa: SLF001
            [fake, "exec"],
            env=env,
            timeout=3,
            heartbeat_path=heartbeat,
            heartbeat_meta={"model": "m"},
            stdin_text="",
        )
    watcher.join(timeout=2)
    assert seen, "no heartbeat was written"
    assert seen[0]["runner_pid"] == os.getpid()
    assert isinstance(seen[0]["codex_pgid"], int) and seen[0]["codex_pgid"] > 0
    final = json.loads(heartbeat.read_text(encoding="utf-8"))  # retained final record
    assert final["ended"] and final["child_state"] == "gone"


@pytest.mark.slow
def test_runner_sigterm_relay_kills_codex_group(tmp_path: Path) -> None:
    """SIGTERM to the RUNNER relays into codex's group — what a consumer's killpg does."""
    fixture = make_three_seats(tmp_path)
    sentinel = fixture.home / "grandchild.touched"
    fixture.scenarios(private="hang_with_grandchild")
    script = (
        "import sys;"
        f"sys.argv = ['run', '-C', {str(fixture.workdir)!r}, '-t', '0', '-j', 'hi'];"
        "from command_center.codex_in_claude import main;"
        "raise SystemExit(main(sys.argv))"
    )
    env = fixture.env(FAKE_CODEX_SENTINEL=str(sentinel), PATH=_fake_codex_path(tmp_path))
    root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join([root, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    runner = subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 15
    while not fixture.calls() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert fixture.calls(), "the runner never launched the fake codex"
    pgid = fixture.calls()[0]["pgid"]
    runner.send_signal(signal.SIGTERM)
    runner.wait(timeout=15)
    # The grandchild shares codex's group: once the group is gone it can never touch
    # the sentinel, so there is no need to sit out its 8 s fuse.
    assert _eventually(lambda: _group_gone(pgid), 9)
    assert not sentinel.exists()


# ── progress watchdog + sleep guard (2026-09-08) ──────────────────────────────────
#
# The seven-hour hang: this laptop idle-slept one minute after an unattended debate
# round launched (`pmset sleep 1`, no assertion held), and the woken codex 0.152.1
# looped `{"type":"error","message":"Reconnecting... waiting for network …"}` on stdout
# plus `ERROR codex_models_manager` on stderr FOREVER. The old watchdog counted every
# line as activity, so nothing fired. What is guarded below: only PROGRESS resets the
# idle clock, the allowance shrinks the moment codex names the network or the machine
# is caught suspended, a run that never gets a model response is killed at startup,
# and a caffeinate assertion is held for exactly the run.

# A recording `caffeinate` that never exits by itself: it logs its argv + its OWN pid
# (`exec` keeps it) so a test can prove the runner released the assertion it took.
# `$FAKE_CAFFEINATE_HOLD=0` makes it return at once — used only to warm it up.
_FAKE_CAFFEINATE = r"""#!/bin/sh
args=""
sep=""
for arg in "$@"; do
  args="$args$sep\"$arg\""
  sep=", "
done
printf '{"argv": [%s], "pid": %s}\n' "$args" "$$" >> "$FAKE_CAFFEINATE_LOG"
exec sleep "${FAKE_CAFFEINATE_HOLD:-60}"
"""


def _fake_caffeinate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the recording ``caffeinate`` first on ``$PATH``; return its JSON-lines log.

    The warm-up run is not cosmetic: macOS charges ~350 ms of syspolicy checking to the
    FIRST ``execve`` of a newly written executable, and a happy-path round is over in
    ~200 ms — so without it the runner's release SIGTERM reaches the fake before it has
    executed a single line and the call is never recorded. A warmed script spawns in
    ~8 ms, like the real ``caffeinate`` would.
    """
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "caffeinate"
    script.write_text(_FAKE_CAFFEINATE, encoding="utf-8")
    script.chmod(0o755)
    log = tmp_path / "caffeinate-calls.jsonl"
    subprocess.run(  # warm-up: log elsewhere, `sleep 0`, exit immediately
        [str(script), "-warmup"],
        env={
            **os.environ,
            "FAKE_CAFFEINATE_LOG": str(tmp_path / "caffeinate-warmup.jsonl"),
            "FAKE_CAFFEINATE_HOLD": "0",
        },
        timeout=30,
        check=True,
    )
    monkeypatch.setenv("FAKE_CAFFEINATE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return log


def _caffeinate_calls(log: Path) -> list[dict]:
    """Every fake-caffeinate invocation so far, in order."""
    try:
        text = log.read_text(encoding="utf-8")
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _eventually(probe: Callable[[], bool], seconds: float) -> bool:
    """Poll *probe* for up to *seconds* — a kill is a signal, not an instant."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if probe():
            return True
        time.sleep(0.05)
    return probe()


@pytest.mark.slow
def test_network_trouble_lines_are_not_progress(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """A LOUD dead-network loop is a stall: those lines never reset the idle clock."""
    three_seats.scenarios(private="network_dead")
    started = time.monotonic()
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=3)) == cic.EX_NETWORK
    assert time.monotonic() - started < 15
    error = _envelope(capsys)["error"]
    assert error["kind"] == "network"
    assert "network" in error["message"]
    assert _eventually(lambda: _group_gone(three_seats.calls()[0]["pgid"]), 3)


@pytest.mark.slow
def test_network_idle_allowance_shrinks(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once codex names the network the generous plain allowance no longer applies."""
    monkeypatch.setenv("CODEX_IN_CLAUDE_NET_IDLE", "2")
    three_seats.scenarios(private="network_dead")
    # 2s allowance vs a 300s plain one; 240s is far above any load yet below 300, so a
    # regression fails instead of hanging.
    started = time.monotonic()
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=300)) == cic.EX_NETWORK
    assert time.monotonic() - started < 240
    assert _envelope(capsys)["error"]["kind"] == "network"


@pytest.mark.slow
def test_startup_guard_kills_a_run_without_model_response(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`thread.started` + `turn.started` are emitted LOCALLY and prove nothing."""
    monkeypatch.setenv("CODEX_IN_CLAUDE_STARTUP_TIMEOUT", "2")
    three_seats.scenarios(private="silent_after_start")
    # 2s startup guard vs a 300s idle allowance; 240s is far above any load yet below 300,
    # so a regression fails instead of hanging.
    started = time.monotonic()
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=300)) == cic.EX_TIMEOUT
    assert time.monotonic() - started < 240
    error = _envelope(capsys)["error"]
    assert error["kind"] == "startup_timeout"
    assert "model response" in error["message"]


@pytest.mark.slow
def test_trouble_followed_by_progress_is_not_killed(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reconnect FLAP that recovers must not be killed — trouble is not a verdict."""
    monkeypatch.setenv("CODEX_IN_CLAUDE_NET_IDLE", "1")
    three_seats.scenarios(private={"scenario": "trouble_then_ok", "reply": "recovered"})
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=5)) == cic.EX_OK
    assert _envelope(capsys)["reply"] == "recovered"


@pytest.mark.slow
def test_silence_after_https_fallback_is_killed_at_the_plain_limit(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The HTTPS fallback was killed as a dead network; it ends that, but not the watchdog."""
    monkeypatch.setenv("CODEX_IN_CLAUDE_NET_IDLE", "1")
    three_seats.scenarios(private="fallback_then_silent")
    ns = _run_ns(three_seats, timeout=0, idle_timeout=3, ephemeral=True)
    code = cic.cmd_run(ns)
    error = _envelope(capsys)["error"]
    assert (code, error["kind"]) == (cic.EX_TIMEOUT, "stalled")
    assert "--resume" not in error["message"]
    assert "start the round again" in error["message"]


@pytest.mark.parametrize("ephemeral", [False, True])
def test_kill_message_offers_resume_only_with_a_session_file(
    three_seats: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ephemeral: bool,
) -> None:
    """A killed --ephemeral round told the caller to resume a session that never existed."""

    def time_out(cmd: list[str], **_: object) -> None:
        raise subprocess.TimeoutExpired(
            cmd, 60, output='{"type":"thread.started","thread_id":"some-session"}\n'
        )

    monkeypatch.setattr(cic, "_exec_codex", time_out)
    assert cic.cmd_run(_run_ns(three_seats, ephemeral=ephemeral)) == cic.EX_TIMEOUT
    message = _envelope(capsys)["error"]["message"]
    assert ("--resume some-session" in message) is not ephemeral
    assert ("start the round again" in message) is ephemeral


@pytest.mark.parametrize(
    ("bundle", "given", "expected"),
    [
        pytest.param("PEM", {}, {"SSL_CERT_FILE": "<bundle>"}, id="nothing-set"),
        pytest.param(
            "PEM", {"SSL_CERT_FILE": "/own.pem"}, {"SSL_CERT_FILE": "/own.pem"}, id="file-set"
        ),
        pytest.param("PEM", {"SSL_CERT_DIR": "/own"}, {"SSL_CERT_DIR": "/own"}, id="dir-set"),
        pytest.param(
            "PEM",
            {"SSL_CERT_FILE": "", "SSL_CERT_DIR": ""},
            {"SSL_CERT_FILE": "<bundle>", "SSL_CERT_DIR": ""},
            id="empty-values-count-as-unset",
        ),
        pytest.param(None, {}, {}, id="bundle-missing"),
        pytest.param("", {}, {}, id="bundle-empty"),
    ],
)
def test_codex_env_names_a_root_certificate_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bundle: str | None,
    given: dict[str, str],
    expected: dict[str, str],
) -> None:
    """Without the file codex reads the keychain, which on a busy Mac can return no roots."""
    pem = tmp_path / "cert.pem"
    if bundle is not None:
        pem.write_text(bundle, encoding="utf-8")
    monkeypatch.setattr(cic, "SYSTEM_CA_BUNDLE", pem)
    env = cic.codex_exec_env(given, home=tmp_path)
    assert env.pop("CODEX_HOME") == str(tmp_path)
    assert env == {key: value.replace("<bundle>", str(pem)) for key, value in expected.items()}


@pytest.mark.slow
def test_suspended_machine_is_detected_and_reported(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 1s tick that took an hour = the machine slept; the report SAYS so."""
    calls = 0

    def slept_clock() -> float:
        """Wall clock that jumps an hour between two supervision ticks."""
        nonlocal calls
        calls += 1
        return time.time() + (3600.0 if calls > 3 else 0.0)

    monkeypatch.setattr(cic, "_wall_clock", slept_clock)
    monkeypatch.setenv("CODEX_IN_CLAUDE_POST_SLEEP_IDLE", "2")
    three_seats.scenarios(private="hang")
    started = time.monotonic()
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=60)) == cic.EX_NETWORK
    assert time.monotonic() - started < 15
    error = _envelope(capsys)["error"]
    assert error["kind"] == "slept"
    assert "suspended" in error["message"]


@pytest.mark.slow
def test_caffeinate_is_held_for_the_run_and_released(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`caffeinate -i -w <codex pid>` for exactly the run — on the ok AND killed paths."""
    monkeypatch.delenv("CODEX_IN_CLAUDE_NO_CAFFEINATE", raising=False)
    log = _fake_caffeinate(tmp_path, monkeypatch)
    three_seats.scenarios(private={"scenario": "ok", "reply": "awake"})
    assert cic.cmd_run(_run_ns(three_seats, json=False)) == cic.EX_OK
    assert _eventually(lambda: len(_caffeinate_calls(log)) == 1, 3)
    held = _caffeinate_calls(log)[0]
    assert held["argv"] == ["-i", "-w", str(three_seats.calls()[0]["pgid"])]
    assert _eventually(lambda: _pid_gone(int(held["pid"])), 3)

    # Every seat, because the fill policy's round-robin moves the leading seat after
    # phase 1's recorded attempt — and a network kill is terminal, so only one runs.
    three_seats.scenarios(private="network_dead", de="network_dead", default="network_dead")
    assert cic.cmd_run(_run_ns(three_seats, timeout=0, idle_timeout=3)) == cic.EX_NETWORK
    assert _eventually(lambda: len(_caffeinate_calls(log)) == 2, 3)
    killed = _caffeinate_calls(log)[1]
    assert killed["argv"] == ["-i", "-w", str(three_seats.calls()[1]["pgid"])]
    assert _eventually(lambda: _pid_gone(int(killed["pid"])), 3)


@pytest.mark.slow
def test_no_caffeinate_when_opted_out(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`$CODEX_IN_CLAUDE_NO_CAFFEINATE=1` takes no assertion at all."""
    log = _fake_caffeinate(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_IN_CLAUDE_NO_CAFFEINATE", "1")
    three_seats.scenarios(private={"scenario": "ok", "reply": "no assertion"})
    assert cic.cmd_run(_run_ns(three_seats, json=False)) == cic.EX_OK
    assert _caffeinate_calls(log) == []


@pytest.mark.parametrize(
    ("line", "stderr", "expected"),
    [
        pytest.param(
            '{"type":"error","message":"Reconnecting... waiting for network '
            '(Connection failed: error sending request)"}',
            False,
            (False, False, True),
            id="stdout-error-event-is-network-trouble",
        ),
        pytest.param(
            '{"type":"item.completed","item":{"id":"i","type":"agent_message","text":"hi"}}',
            False,
            (True, True, False),
            id="stdout-item-is-progress-and-work",
        ),
        pytest.param(
            '{"type":"thread.started","thread_id":"x"}',
            False,
            (True, False, False),
            id="stdout-thread-start-is-progress-but-not-work",
        ),
        pytest.param(
            '{"type":"item.completed","item":{"id":"i","type":"error","message":"stream '
            'disconnected before completion"}}',
            False,
            (False, False, True),
            id="stdout-error-ITEM-is-network-trouble",
        ),
        pytest.param(
            '{"type":"item.completed","item":{"id":"i","type":"error","message":"Falling back '
            'from WebSockets to HTTPS transport. stream disconnected before completion"}}',
            False,
            (True, False, False),
            id="stdout-https-fallback-is-progress-but-not-work",
        ),
        pytest.param(
            "2026-09-08T06:50:08.463644Z ERROR codex_models_manager::manager: failed to "
            "refresh available models: Connection failed: error sending request",
            True,
            (False, False, True),
            id="stderr-ERROR-log-is-network-trouble",
        ),
        pytest.param(
            "2026-09-08T06:50:08.463644Z WARN something unrelated",
            True,
            (False, False, False),
            id="stderr-WARN-log-is-trouble-but-not-network",
        ),
        pytest.param(
            "Reading additional input from stdin...",
            True,
            (True, False, False),
            id="stderr-plain-line-is-progress",
        ),
        pytest.param(
            "not json at all",
            False,
            (True, False, False),
            id="stdout-unknown-output-is-never-a-reason-to-kill",
        ),
        pytest.param("", False, (False, False, False), id="blank-stdout-is-nothing"),
        pytest.param("   \n", True, (False, False, False), id="blank-stderr-is-nothing"),
    ],
)
def test_classify_output_line(line: str, stderr: bool, expected: tuple[bool, bool, bool]) -> None:
    """The watchdog's ONLY input: progress / work / network for one output line."""
    verdict = cic.classify_output_line(line, stderr=stderr)
    assert (verdict.progress, verdict.work, verdict.network) == expected


@pytest.mark.slow
def test_heartbeat_carries_health_fields(three_seats: SeatFixture, tmp_path: Path) -> None:
    """The heartbeat publishes the health the runner decides on: idle/slept/trouble."""
    heartbeat = tmp_path / "hb-health.json"
    fake, env = _fake_exec(three_seats, "network_dead")
    with _watch_heartbeat(heartbeat) as seen, pytest.raises(cic.CodexStalledError) as excinfo:
        cic._exec_codex(  # noqa: SLF001
            [fake, "exec"],
            env=env,
            timeout=0,
            idle_timeout=7,  # >= 6 ticks, so the tick-5 heartbeat is reached
            heartbeat_path=heartbeat,
            heartbeat_meta={"model": "m"},
            stdin_text="",
        )
    assert excinfo.value.reason == "network"
    troubled = [snap for snap in seen if int(snap.get("trouble") or 0) >= 1]
    assert troubled, "no heartbeat reported the trouble lines codex was printing"
    assert "caffeinate_pid" in troubled[0]  # None without caffeinate / with the opt-out
    assert troubled[0]["slept_s"] == 0
    final = json.loads(heartbeat.read_text(encoding="utf-8"))  # retained final record
    assert final["ended"] and final["child_state"] == "gone"


def test_exit_codes_for_new_kinds(capsys: pytest.CaptureFixture[str]) -> None:
    """A dead network / a slept machine is EX_NETWORK; no model response is EX_TIMEOUT."""
    for kind, code in (
        ("network", cic.EX_NETWORK),
        ("slept", cic.EX_NETWORK),
        ("startup_timeout", cic.EX_TIMEOUT),
    ):
        assert cic._run_exit_code(cic.RunResult(error_kind=kind)) == code  # noqa: SLF001
        result = cic.RunResult(error_kind=kind, error_message=f"{kind} killed the round")
        assert cic._run_error_exit(result) == code  # noqa: SLF001
        assert f"ERROR: {kind} killed the round" in capsys.readouterr().err


def test_runs_view_shows_health(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """`runs` shows WHY a live round is quiet: caffeinated, slept, trouble lines."""
    runs = three_seats.home / "runs"  # three_seats sets $CODEX_IN_CLAUDE_RUNS_DIR here
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "live.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "model": "m",
                "effort": "low",
                "repo": "/r",
                "elapsed_s": 125,
                "idle_s": 7,
                "lines": 3,
                "last_line": "x",
                "caffeinate_pid": 4242,
                "slept_s": 125,
                "trouble": 3,
            }
        ),
        encoding="utf-8",
    )
    assert cic.cmd_runs(argparse.Namespace(json=False)) == cic.EX_OK
    out = capsys.readouterr().out
    assert "caffeinated" in out
    assert "slept 2m05s" in out
    assert "3 trouble line(s) since progress" in out
