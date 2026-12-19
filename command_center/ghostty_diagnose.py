#!/usr/bin/env python3
"""``ccc update-window -D/--diagnose`` under ``launcher = "ghostty"``: can this context reach
Ghostty?

Read-only and bounded, run from the invoking context (a Bash, the update-window LaunchAgent)
so the answer is about THAT executable's Automation identity. It stops at the first failure:

1. ``app`` — Ghostty.app is installed (a file / LaunchServices lookup, no Apple event);
2. ``running`` — Ghostty is running (NSWorkspace; never launched by the probe);
3. ``automation`` — one bounded Apple event that counts Ghostty's terminal collection
   (``count of terminals``; no ``activate``, nothing opened, typed or closed) is answered;
   a denial (``-1743`` / ``-1744``) or another Apple-event error fails here;
4. ``timeout`` — the same event did not answer within :data:`APPLE_EVENT_TIMEOUT_SEC` (a
   pending Automation prompt looks exactly like this);
5. ``reply`` — the answer parses (``ok <count>``); an empty collection (``0``) is valid.

The record has the iTerm diagnose's shape (``ok`` / ``outcome`` / ``stages``) and the same
exit codes (0 = every stage passed, 1 otherwise). This module never imports
``iterm_diagnose``, ``iterm_api``, ``iterm_conn`` or the ``iterm2`` package.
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
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Outcome codes, in stage order; ``ok`` = every stage passed.
OUTCOMES = (
    "app_absent",
    "app_not_running",
    "automation_failed",
    "query_timeout",
    "reply_malformed",
    "ok",
)

APPLE_EVENT_TIMEOUT_SEC = 8.0
GHOSTTY_BUNDLE_ID = "com.mitchellh.ghostty"

#: Counts the terminal collection; the running check comes first, so the query never
#: launches Ghostty (a quit between the two stages answers ``not-running``).
COUNT_SCRIPT = f"""
if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
tell application id "{GHOSTTY_BUNDLE_ID}" to return "ok " & (count of terminals)
"""
_REPLY = re.compile(r"^ok (\d+)$")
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
#: The error numbers that mean "Automation is denied for this executable".
DENIED_ERRNOS = frozenset({-1743, -1744})


@dataclass
class AppleEvent:
    """One bounded ``osascript`` run: ``rc`` ``None`` = no answer in time."""

    rc: int | None
    stdout: str = ""
    stderr: str = ""


def run_apple_event(script: str, timeout: float = APPLE_EVENT_TIMEOUT_SEC) -> AppleEvent:
    """``osascript -e script`` bounded by *timeout* (:func:`terminal._osascript_detailed`)."""
    from . import terminal  # pylint: disable=import-outside-toplevel

    rc, out, err = terminal._osascript_detailed(  # pylint: disable=protected-access
        script, timeout
    )
    return AppleEvent(rc, out, err)


def _installed() -> bool:
    """Ghostty.app under /Applications or ~/Applications, or known to LaunchServices."""
    if any(
        (base / "Ghostty.app").exists()
        for base in (Path("/Applications"), Path.home() / "Applications")
    ):
        return True
    try:
        import AppKit  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False
    workspace = AppKit.NSWorkspace.sharedWorkspace()  # pylint: disable=no-member
    return workspace.URLForApplicationWithBundleIdentifier_(GHOSTTY_BUNDLE_ID) is not None


def _running() -> bool | None:
    """True when Ghostty is running — checked WITHOUT an Apple event (NSWorkspace);
    ``None`` when AppKit is unavailable (unknown)."""
    try:
        import AppKit  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    except ImportError:
        return None
    running = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(  # pylint: disable=no-member
        GHOSTTY_BUNDLE_ID
    )
    return bool(running) and len(running) > 0


@dataclass
class DiagnoseDeps:
    """One seam per side effect (tests fake them all)."""

    installed: Callable[[], bool] = _installed
    running: Callable[[], bool | None] = _running
    apple_event: Callable[[str, float], AppleEvent] = run_apple_event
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
    }


def _stage(name: str, ok: bool, **detail: Any) -> dict[str, Any]:
    return {"stage": name, "ok": ok, **{k: v for k, v in detail.items() if v not in ("", None)}}


def _error_detail(event: AppleEvent) -> dict[str, Any]:
    text = " ".join((event.stderr or "").split())[-200:]
    match = _AE_ERROR.search(text)
    errno = int(match.group(1)) if match else None
    return {
        "error": text or f"exit {event.rc}",
        "errno": errno,
        "meaning": AE_ERRORS.get(errno) if errno is not None else None,
        "denied": True if errno in DENIED_ERRNOS else None,
    }


def diagnose(  # pylint: disable=too-many-return-statements  # one per stage
    deps: DiagnoseDeps | None = None,
) -> dict[str, Any]:
    """Walk the stages; the record names the first failing one as ``outcome``."""
    deps = deps or DiagnoseDeps()
    record: dict[str, Any] = {
        "terminal": "ghostty",
        "identity": _identity(deps),
        "pane": None,
        "stages": [],
    }
    stages: list[dict[str, Any]] = record["stages"]

    def done(outcome: str) -> dict[str, Any]:
        record["outcome"] = outcome
        record["ok"] = outcome == "ok"
        return record

    if not deps.installed():
        stages.append(_stage("app", False, error="Ghostty.app is not installed"))
        return done("app_absent")
    stages.append(_stage("app", True))
    running = deps.running()
    if running is False:
        stages.append(_stage("running", False, error="Ghostty is not running"))
        return done("app_not_running")
    unknown = "unknown without AppKit; the query re-checks it" if running is None else ""
    stages.append(_stage("running", True, note=unknown))
    event = deps.apple_event(COUNT_SCRIPT, APPLE_EVENT_TIMEOUT_SEC)
    if event.rc is None:
        stages.append(
            _stage(
                "timeout",
                False,
                error=f"no answer within {APPLE_EVENT_TIMEOUT_SEC:g} s",
                meaning="a pending Automation prompt or a wedged Ghostty",
            )
        )
        return done("query_timeout")
    if event.rc != 0:
        stages.append(_stage("automation", False, **_error_detail(event)))
        return done("automation_failed")
    stages.append(_stage("automation", True))
    reply = (event.stdout or "").strip()
    if reply == "not-running":
        stages.append(_stage("reply", False, error="Ghostty quit during the probe"))
        return done("app_not_running")
    match = _REPLY.match(reply)
    if not match:
        stages.append(_stage("reply", False, error="malformed reply", reply=reply[:80]))
        return done("reply_malformed")
    stages.append(_stage("reply", True, terminals=int(match.group(1))))
    return done("ok")


def human(record: dict[str, Any]) -> str:
    """A few readable lines for a terminal run."""
    lines = [
        f"Ghostty diagnose: {record['outcome']}  "
        f"(launchd label: {record['identity']['launchd_label'] or '-'})"
    ]
    for stage in record["stages"]:
        extra = {k: v for k, v in stage.items() if k not in ("stage", "ok")}
        mark = "ok  " if stage["ok"] else "FAIL"
        lines.append(f"  {mark} {stage['stage']:<10} {json.dumps(extra, ensure_ascii=False)}")
    return "\n".join(lines)


def run(args: argparse.Namespace, deps: DiagnoseDeps | None = None) -> int:
    """``ccc update-window -D`` under Ghostty: 0 when every stage passed, 1 otherwise."""
    record = diagnose(deps)
    if getattr(args, "json", False):
        print(json.dumps(record, indent=2, ensure_ascii=False, default=str))
    else:
        print(human(record))
    return 0 if record["ok"] else 1
