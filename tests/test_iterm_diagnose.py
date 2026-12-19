"""``ccc update-window -D``: the staged, read-only iTerm diagnose (tp#3247 B10a)."""

from __future__ import annotations

import argparse
import json
import plistlib
from pathlib import Path
from typing import Any

import pytest

from command_center import iterm_diagnose as diag
from command_center import update_window
from command_center.iterm_diagnose import AppleEvent, DiagnoseDeps, PaneRead

COOKIE = "c00kie-secret k3y-secret"
PANE = "w0t0p0:ABCD-1234"


def _good_read() -> PaneRead:
    return PaneRead(
        True,
        screen_lines=40,
        job_pid="4242",
        tty="/dev/ttys009",
        job_name="claude",
        composer="empty",
        composer_mode="prompt",
    )


def _deps(
    *,
    running: bool = True,
    version: AppleEvent | None = None,
    cookie: AppleEvent | None = None,
    connect: Any = None,
    locked: bool | None = True,
    calls: list[Any] | None = None,
) -> DiagnoseDeps:
    log = calls if calls is not None else []

    def apple_event(script: str, _timeout: float) -> AppleEvent:
        log.append(("ae", script))
        if script == diag.VERSION_SCRIPT:
            return version or AppleEvent(True, stdout="3.7.7\n")
        return cookie or AppleEvent(True, stdout=COOKIE + "\n")

    def default_connect(creds: tuple[str, str], uuid: str, _timeout: float) -> PaneRead | None:
        log.append(("connect", creds, uuid))
        return _good_read() if uuid else None

    return DiagnoseDeps(
        running=lambda: running,
        apple_event=apple_event,
        cookie_script=lambda: "COOKIE-SCRIPT",
        connect=connect or default_connect,
        locked=lambda: locked,
        auth_disabled=lambda: False,
        environ={"XPC_SERVICE_NAME": "com.example.ccc-iterm-diagnose"},
    )


def _stage(record: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in record["stages"] if s["stage"] == name)


def test_all_stages_pass_with_a_fixture_pane() -> None:
    calls: list[Any] = []
    record = diag.diagnose(PANE, _deps(calls=calls))
    assert record["outcome"] == "ok" and record["ok"] is True
    assert [s["stage"] for s in record["stages"]] == [
        "app",
        "automation",
        "cookie",
        "transport",
        "pane",
        "screen",
        "foreground",
        "composer",
    ]
    assert record["pane"] == "ABCD-1234"
    assert record["screen_locked"] is True
    assert record["identity"]["launchd_label"] == "com.example.ccc-iterm-diagnose"
    assert ("connect", ("c00kie-secret", "k3y-secret"), "ABCD-1234") in calls
    assert _stage(record, "foreground")["job_pid"] == "4242"
    assert _stage(record, "composer")["state"] == "empty"


def test_the_cookie_never_reaches_the_record() -> None:
    text = json.dumps(diag.diagnose(PANE, _deps()))
    assert "secret" not in text
    assert _stage(json.loads(text), "cookie") == {"stage": "cookie", "ok": True, "received": True}


def test_without_a_pane_the_transport_is_the_last_stage() -> None:
    record = diag.diagnose("", _deps())
    assert record["outcome"] == "ok"
    assert record["stages"][-1]["stage"] == "transport"


def test_absent_app_sends_no_apple_event() -> None:
    calls: list[Any] = []
    record = diag.diagnose(PANE, _deps(running=False, calls=calls))
    assert record["outcome"] == "app_absent" and record["ok"] is False
    assert not calls


def test_automation_denied_names_the_error_number() -> None:
    denied = AppleEvent(
        False, error="execution error: Not authorized to send Apple events to iTerm2. (-1743)"
    )
    denied.errno = -1743
    calls: list[Any] = []
    record = diag.diagnose(PANE, _deps(version=denied, calls=calls))
    assert record["outcome"] == "automation_failed"
    stage = _stage(record, "automation")
    assert stage["errno"] == -1743 and "Automation consent" in stage["meaning"]
    assert ("ae", "COOKIE-SCRIPT") not in calls  # stops at the first failure


def test_automation_prompt_pending_is_a_timeout() -> None:
    pending = AppleEvent(False, error="no answer within 8 s", timed_out=True)
    record = diag.diagnose(PANE, _deps(version=pending))
    assert record["outcome"] == "automation_failed"
    assert _stage(record, "automation")["timed_out"] is True


def test_failed_cookie_request() -> None:
    failed = AppleEvent(False, error="iTerm2 got an error: denied (-10004)", errno=-10004)
    calls: list[Any] = []
    record = diag.diagnose(PANE, _deps(cookie=failed, calls=calls))
    assert record["outcome"] == "cookie_failed"
    assert _stage(record, "cookie")["meaning"] == "privilege violation"
    assert not [c for c in calls if c[0] == "connect"]


def test_malformed_cookie_reply() -> None:
    record = diag.diagnose(PANE, _deps(cookie=AppleEvent(True, stdout="only-one\n")))
    assert record["outcome"] == "cookie_failed"
    assert _stage(record, "cookie")["error"] == "malformed cookie reply"


def test_failed_transport() -> None:
    def refuse(*_a: Any) -> PaneRead | None:
        raise ConnectionRefusedError("[Errno 61] Connection refused")

    record = diag.diagnose(PANE, _deps(connect=refuse))
    assert record["outcome"] == "transport_failed"
    stage = _stage(record, "transport")
    assert stage["error"] == "ConnectionRefusedError" and "refused" in stage["detail"]


def test_transport_timeout_is_named() -> None:
    def hang(*_a: Any) -> PaneRead | None:
        raise TimeoutError()

    record = diag.diagnose(PANE, _deps(connect=hang))
    assert record["outcome"] == "transport_failed"
    assert _stage(record, "transport")["error"] == "TimeoutError"


@pytest.mark.parametrize(
    ("read", "outcome", "failed"),
    [
        (PaneRead(False), "pane_missing", "pane"),
        (None, "pane_missing", "pane"),
        (PaneRead(True, screen_error="RPCException"), "screen_failed", "screen"),
        (
            PaneRead(True, screen_lines=10, vars_error="RPCException"),
            "foreground_failed",
            "foreground",
        ),
        (PaneRead(True, screen_lines=10, tty="/dev/ttys1"), "foreground_failed", "foreground"),
        (
            PaneRead(True, screen_lines=10, job_pid="1", tty="/dev/ttys1", composer="unreadable"),
            "composer_unreadable",
            "composer",
        ),
    ],
)
def test_pane_readback_failures(read: PaneRead | None, outcome: str, failed: str) -> None:
    record = diag.diagnose(PANE, _deps(connect=lambda *_a: read))
    assert record["outcome"] == outcome
    assert record["stages"][-1]["stage"] == failed
    assert record["stages"][-1]["ok"] is False


def test_composer_with_text_still_reads_back() -> None:
    read = PaneRead(True, screen_lines=5, job_pid="7", tty="/dev/ttys2", composer="text")
    record = diag.diagnose(PANE, _deps(connect=lambda *_a: read))
    assert record["outcome"] == "ok"
    assert _stage(record, "composer")["state"] == "text"


def test_run_exit_codes_and_human_output(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(json=False, pane=PANE, plist=False)
    assert diag.run(args, _deps()) == 0
    assert "iTerm diagnose: ok" in capsys.readouterr().out
    args = argparse.Namespace(json=True, pane=PANE, plist=False)
    assert diag.run(args, _deps(running=False)) == 1
    assert json.loads(capsys.readouterr().out)["outcome"] == "app_absent"


def test_apple_event_parses_the_error_number(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Done:
        returncode = 1
        stdout = ""
        stderr = "36:60: execution error: Not authorized to send Apple events to iTerm2. (-1743)\n"

    monkeypatch.setattr(diag.shutil, "which", lambda _n: "/usr/bin/osascript")
    monkeypatch.setattr(diag.subprocess, "run", lambda *_a, **_k: _Done())
    event = diag.run_apple_event("x", 1)
    assert not event.ok and event.errno == -1743


def test_apple_event_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(*_a: Any, **_k: Any) -> Any:
        raise diag.subprocess.TimeoutExpired("osascript", 1)

    monkeypatch.setattr(diag.shutil, "which", lambda _n: "/usr/bin/osascript")
    monkeypatch.setattr(diag.subprocess, "run", hang)
    event = diag.run_apple_event("x", 1)
    assert event.timed_out and not event.ok


def test_scratch_plist_uses_the_installed_program_prefix(tmp_path: Path) -> None:
    installed = tmp_path / "com.example.ccc-update-window.plist"
    installed.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.example.ccc-update-window",
                "ProgramArguments": ["/opt/py/bin/python", "/opt/bin/ccc", "update-window"],
                "EnvironmentVariables": {"HOME": "/home/x", "PATH": "/opt/bin:/usr/bin"},
                "LimitLoadToSessionType": "Aqua",
                "StartInterval": 1800,
            }
        )
    )
    data = plistlib.loads(diag.scratch_plist("FIXTURE-UUID", installed).encode())
    assert data["Label"] == "com.example.ccc-iterm-diagnose"
    assert data["ProgramArguments"] == [
        "/opt/py/bin/python",
        "/opt/bin/ccc",
        "update-window",
        "-D",
        "-j",
        "-p",
        "FIXTURE-UUID",
    ]
    assert data["EnvironmentVariables"] == {"HOME": "/home/x", "PATH": "/opt/bin:/usr/bin"}
    assert data["LimitLoadToSessionType"] == "Aqua"
    assert data["RunAtLoad"] is True
    assert "StartInterval" not in data


@pytest.mark.parametrize(("pane", "plist"), [("", False), (PANE, False), ("", True)])
def test_update_window_routes_diagnose_without_a_tick(
    monkeypatch: pytest.MonkeyPatch, pane: str, plist: bool
) -> None:
    """Under an iTerm launcher ``-D`` (with ``-p`` / ``-P`` too) stays the iTerm diagnose."""
    from command_center import ghostty_diagnose, terminal

    seen: list[argparse.Namespace] = []

    def fake(args: argparse.Namespace) -> int:
        seen.append(args)
        return 7

    monkeypatch.setattr(diag, "run", fake)
    monkeypatch.setattr(terminal, "gui_backend", lambda: terminal.BACKEND_ITERM)
    monkeypatch.setattr(ghostty_diagnose, "run", lambda _a: pytest.fail("ghostty probe ran"))
    args = argparse.Namespace(diagnose=True, plist=plist, pane=pane, json=True)
    assert update_window.run(args) == 7
    assert seen == [args]
