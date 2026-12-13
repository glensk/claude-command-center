#!/usr/bin/env python3
"""``ccc update-window -D/--diagnose``: why the night park cannot reach iTerm (tp#3247 B10a).

Read-only. Run by the INSTALLED Aqua job's executable, environment and Automation identity
(a scratch agent ``<prefix>.ccc-iterm-diagnose`` whose ProgramArguments prefix is the
update-window agent's own, see :func:`scratch_plist`), it walks the park's own path to iTerm
one stage at a time and stops at the first failure:

1. ``app`` — iTerm2 is running (NSWorkspace; no Apple event to an absent app);
2. ``automation`` — a bounded Apple event (``version``) is answered: the gate the park's
   screen and variable reads pass first (``terminal._iterm_reachable_by_apple_event``);
3. ``cookie`` — the bounded cookie request (the same Apple event ``iterm2.auth`` sends
   unbounded, in-process) returns a cookie and key;
4. ``transport`` — the websocket handshake with exactly that cookie (the package's own
   in-process authentication refused, :func:`iterm_api.scoped_auth_env`);
5. ``pane`` (with ``-p``) — over that connection the fixture pane is found, its screen read,
   its foreground process (``jobPid``/``tty``) read, and its composer classified.

A ``terminal-probe`` (a tab-launch ladder that can land in tmux) or a bare API connection
proves none of this. Nothing is typed, opened or closed; the cookie and the screen text never
leave this process (only "received", line counts and the composer's classification do).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import argparse
import asyncio
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Outcome codes, in stage order; ``ok`` = every stage that ran passed.
OUTCOMES = (
    "app_absent",
    "automation_failed",
    "cookie_failed",
    "transport_failed",
    "pane_missing",
    "screen_failed",
    "foreground_failed",
    "composer_unreadable",
    "ok",
)

APPLE_EVENT_TIMEOUT_SEC = 8.0
TRANSPORT_TIMEOUT_SEC = 8.0
#: The scratch agent's label suffix (under the update-window agent's reverse-DNS prefix).
SCRATCH_SUFFIX = "ccc-iterm-diagnose"

VERSION_SCRIPT = 'tell application "iTerm2" to version'
_AE_ERROR = re.compile(r"\((-?\d+)\)\s*$")
#: Apple-event error numbers worth a name in the readout.
AE_ERRORS = {
    -1743: "not authorized to send Apple events (Automation consent missing or denied)",
    -1744: "Automation consent would require a user prompt",
    -1712: "Apple event timed out",
    -600: "application is not running",
    -609: "connection to the application is invalid",
    -10004: "privilege violation",
}


@dataclass
class AppleEvent:
    """One bounded ``osascript`` run: never its stdout beyond what the caller keeps."""

    ok: bool
    stdout: str = ""
    error: str = ""
    errno: int | None = None
    timed_out: bool = False


def run_apple_event(script: str, timeout: float = APPLE_EVENT_TIMEOUT_SEC) -> AppleEvent:
    """``osascript -e script`` bounded by *timeout*; stderr kept for the error number."""
    if not shutil.which("osascript"):
        return AppleEvent(False, error="no osascript")
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return AppleEvent(False, error=f"no answer within {timeout:g} s", timed_out=True)
    except (subprocess.SubprocessError, OSError) as exc:
        return AppleEvent(False, error=type(exc).__name__)
    if result.returncode == 0:
        return AppleEvent(True, stdout=result.stdout)
    text = " ".join((result.stderr or "").split())[-200:]
    match = _AE_ERROR.search(text)
    return AppleEvent(False, error=text or f"exit {result.returncode}", errno=_errno(match))


def _errno(match: re.Match[str] | None) -> int | None:
    return int(match.group(1)) if match else None


def screen_locked() -> bool | None:
    """The console session's ``CGSSessionScreenIsLocked`` (``ioreg``), ``None`` = unknown."""
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
            capture_output=True,
            timeout=5,
            check=False,
        ).stdout
        users = plistlib.loads(out).get("IOConsoleUsers") or []
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError):
        return None
    for user in users:
        if isinstance(user, dict) and user.get("kCGSSessionUserIDKey") == os.getuid():
            return bool(user.get("CGSSessionScreenIsLocked", False))
    return None


@dataclass
class PaneRead:  # pylint: disable=too-many-instance-attributes  # one field per readback
    """What the pane stage read: classifications and counts only, never text."""

    found: bool
    screen_lines: int | None = None
    screen_error: str = ""
    job_pid: str = ""
    tty: str = ""
    job_name: str = ""
    vars_error: str = ""
    composer: str = ""
    composer_mode: str = ""


async def _read_pane(connection: Any, uuid: str) -> PaneRead:
    """Screen, foreground process and composer of *uuid* over *connection* (read-only)."""
    import iterm2  # pylint: disable=import-outside-toplevel

    from . import composer, terminal  # pylint: disable=import-outside-toplevel
    from .screenread import ScreenRead  # pylint: disable=import-outside-toplevel

    iterm2.app.invalidate_app()
    app = await iterm2.async_get_app(connection)
    session = app.get_session_by_id(uuid) if app is not None else None
    if session is None:
        return PaneRead(False)
    out = PaneRead(True)
    read: ScreenRead | None = None
    try:
        contents = await session.async_get_screen_contents()
        cols = int(session.grid_size.width)
        total = int(contents.number_of_lines)
        start = max(0, total - terminal.SCREEN_TAIL_LINES)
        rows = tuple(
            terminal._screen_cells(contents.line(i), cols)  # pylint: disable=protected-access
            for i in range(start, total)
        )
        cursor = contents.cursor_coord
        y = int(cursor.y) - start
        read = ScreenRead(cols, (int(cursor.x), y if 0 <= y < len(rows) else -1), rows)
        out.screen_lines = len(rows)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        out.screen_error = type(exc).__name__
    try:
        values = {}
        for name in ("jobPid", "tty", "jobName"):
            value = await session.async_get_variable(name)
            values[name] = "" if value is None else str(value)
        out.job_pid, out.tty, out.job_name = values["jobPid"], values["tty"], values["jobName"]
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        out.vars_error = type(exc).__name__
    if read is not None:
        parsed = composer.parse_screen(read)
        out.composer, out.composer_mode = parsed.state, parsed.mode
    return out


def _connect_and_read(creds: tuple[str, str], uuid: str, timeout: float) -> PaneRead | None:
    """Connect with *creds* only (in-process auth refused) and read *uuid* if given.

    Raises on a failed handshake; ``None`` = connected, no pane asked for.
    """
    import iterm2  # pylint: disable=import-outside-toplevel

    from .iterm_api import scoped_auth_env  # pylint: disable=import-outside-toplevel
    from .iterm_conn import close_connection  # pylint: disable=import-outside-toplevel

    async def _go() -> PaneRead | None:
        with scoped_auth_env(*creds):
            connection = await asyncio.wait_for(iterm2.Connection.async_create(), timeout=timeout)
        try:
            if not uuid:
                return None
            return await asyncio.wait_for(_read_pane(connection, uuid), timeout=timeout)
        finally:
            await close_connection(connection)

    return asyncio.run(_go())


def _running() -> bool:
    from .iterm_api import iterm_running  # pylint: disable=import-outside-toplevel

    return iterm_running()


def _cookie_script() -> str:
    from .iterm_api import COOKIE_SCRIPT  # pylint: disable=import-outside-toplevel

    return COOKIE_SCRIPT


def _auth_disabled() -> bool | None:
    try:
        from iterm2 import auth  # pylint: disable=import-outside-toplevel

        return bool(auth.applescript_auth_disabled())
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


@dataclass
class DiagnoseDeps:
    """One seam per side effect (tests fake them all)."""

    running: Callable[[], bool] = _running
    apple_event: Callable[[str, float], AppleEvent] = run_apple_event
    cookie_script: Callable[[], str] = _cookie_script
    connect: Callable[[tuple[str, str], str, float], PaneRead | None] = _connect_and_read
    locked: Callable[[], bool | None] = screen_locked
    auth_disabled: Callable[[], bool | None] = _auth_disabled
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))


def _identity(deps: DiagnoseDeps) -> dict[str, Any]:
    env = deps.environ
    return {
        "executable": sys.executable,
        "argv0": sys.argv[0] if sys.argv else "",
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "launchd_label": env.get("XPC_SERVICE_NAME", ""),
        "term_program": env.get("TERM_PROGRAM", ""),
        "iterm_session": bool(env.get("ITERM_SESSION_ID")),
    }


def _stage(name: str, ok: bool, **detail: Any) -> dict[str, Any]:
    return {"stage": name, "ok": ok, **{k: v for k, v in detail.items() if v not in ("", None)}}


def _ae_detail(event: AppleEvent) -> dict[str, Any]:
    return {
        "error": event.error,
        "errno": event.errno,
        "meaning": AE_ERRORS.get(event.errno) if event.errno is not None else None,
        "timed_out": event.timed_out or None,
    }


def _pane_stages(read: PaneRead | None, uuid: str) -> tuple[list[dict[str, Any]], str]:
    if read is None or not read.found:
        return [_stage("pane", False, pane=uuid, error="no such session")], "pane_missing"
    stages = [_stage("pane", True, pane=uuid)]
    if read.screen_lines is None:
        stages.append(_stage("screen", False, error=read.screen_error or "unreadable"))
        return stages, "screen_failed"
    stages.append(_stage("screen", True, lines=read.screen_lines))
    if read.vars_error or not read.job_pid or not read.tty:
        stages.append(
            _stage("foreground", False, error=read.vars_error or "no jobPid/tty", tty=read.tty)
        )
        return stages, "foreground_failed"
    stages.append(
        _stage("foreground", True, job_pid=read.job_pid, tty=read.tty, job_name=read.job_name)
    )
    if read.composer in ("", "unreadable"):
        stages.append(_stage("composer", False, state=read.composer or "unreadable"))
        return stages, "composer_unreadable"
    stages.append(_stage("composer", True, state=read.composer, mode=read.composer_mode))
    return stages, "ok"


def diagnose(  # pylint: disable=too-many-return-statements
    pane: str = "", deps: DiagnoseDeps | None = None
) -> dict[str, Any]:
    """Walk the stages; the record names the first failing one as ``outcome``."""
    deps = deps or DiagnoseDeps()
    uuid = (pane or "").split(":")[-1].strip()
    record: dict[str, Any] = {
        "screen_locked": deps.locked(),
        "applescript_auth_disabled": deps.auth_disabled(),
        "identity": _identity(deps),
        "pane": uuid or None,
        "stages": [],
    }
    stages: list[dict[str, Any]] = record["stages"]

    def done(outcome: str) -> dict[str, Any]:
        record["outcome"] = outcome
        record["ok"] = outcome == "ok"
        return record

    if not deps.running():
        stages.append(_stage("app", False, error="iTerm2 is not running"))
        return done("app_absent")
    stages.append(_stage("app", True))
    version = deps.apple_event(VERSION_SCRIPT, APPLE_EVENT_TIMEOUT_SEC)
    if not version.ok:
        stages.append(_stage("automation", False, **_ae_detail(version)))
        return done("automation_failed")
    stages.append(_stage("automation", True, iterm_version=version.stdout.strip()[:40]))
    cookie = deps.apple_event(deps.cookie_script(), APPLE_EVENT_TIMEOUT_SEC)
    parts = cookie.stdout.split() if cookie.ok else []
    if len(parts) != 2:
        detail = _ae_detail(cookie) if not cookie.ok else {"error": "malformed cookie reply"}
        stages.append(_stage("cookie", False, **detail))
        return done("cookie_failed")
    stages.append(_stage("cookie", True, received=True))
    try:
        read = deps.connect((parts[0], parts[1]), uuid, TRANSPORT_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        text = " ".join(str(exc).split())[:160]
        stages.append(_stage("transport", False, error=type(exc).__name__, detail=text))
        return done("transport_failed")
    stages.append(_stage("transport", True))
    if not uuid:
        return done("ok")
    more, outcome = _pane_stages(read, uuid)
    stages.extend(more)
    return done(outcome)


def human(record: dict[str, Any]) -> str:
    """A few readable lines for a terminal run."""
    lines = [
        f"iTerm diagnose: {record['outcome']}  (screen locked: {record['screen_locked']}, "
        f"launchd label: {record['identity']['launchd_label'] or '-'})"
    ]
    for stage in record["stages"]:
        extra = {k: v for k, v in stage.items() if k not in ("stage", "ok")}
        mark = "ok  " if stage["ok"] else "FAIL"
        lines.append(f"  {mark} {stage['stage']:<10} {json.dumps(extra, ensure_ascii=False)}")
    return "\n".join(lines)


def scratch_plist(pane: str, installed: Path | None = None) -> str:
    """The scratch agent ``<prefix>.ccc-iterm-diagnose`` (printed, never written or loaded).

    Its ProgramArguments prefix, environment and session type are the INSTALLED
    update-window agent's own (read from its plist; the generated one when none is
    installed), so the diagnose runs under the night job's executable and Automation
    identity. ``RunAtLoad`` only: each ``launchctl kickstart`` is one more run.
    """
    from . import config, launchd  # pylint: disable=import-outside-toplevel

    path = installed or launchd.update_window_plist_path()
    try:
        base = plistlib.loads(path.read_bytes())
    except (OSError, ValueError):
        base = plistlib.loads(launchd.update_window_plist().encode())
    argv = [str(a) for a in base.get("ProgramArguments") or []]
    prefix = argv[: argv.index("update-window")] if "update-window" in argv else argv[:1]
    label = str(base.get("Label") or launchd.update_window_label())
    out = str(config.app_home() / "iterm-diagnose.out")
    payload = {
        "Label": f"{label.rpartition('.')[0] or label}.{SCRATCH_SUFFIX}",
        "ProgramArguments": [*prefix, "update-window", "-D", "-j"] + (["-p", pane] if pane else []),
        "EnvironmentVariables": dict(base.get("EnvironmentVariables") or {}),
        "RunAtLoad": True,
        "LimitLoadToSessionType": base.get("LimitLoadToSessionType", "Aqua"),
        "StandardOutPath": out,
        "StandardErrorPath": out,
    }
    return plistlib.dumps(payload).decode()


def run(args: argparse.Namespace, deps: DiagnoseDeps | None = None) -> int:
    """``ccc update-window -D``: 0 when every stage passed, 1 otherwise; ``-P`` prints the plist."""
    pane = str(getattr(args, "pane", "") or "")
    if getattr(args, "plist", False):
        print(scratch_plist(pane), end="")
        return 0
    record = diagnose(pane, deps)
    if args.json:
        print(json.dumps(record, indent=2, ensure_ascii=False, default=str))
    else:
        print(human(record))
    return 0 if record["ok"] else 1
