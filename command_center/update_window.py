#!/usr/bin/env python3
"""``ccc update-window`` — the time-aware tick that parks sessions for a macOS update night.

tp#3247 B5. Run every 30 min and at login by the ``<prefix>.ccc-update-window`` launchd
agent (``ccc install-update-window``). One run decides from the clock, the boot id and the
open ``ccc reboot-park`` manifests:

* **An open manifest exists** (any time) — never parks again:

  - boot id changed → ``ccc reboot-resume`` for it (post-reboot mode);
  - same boot, park finished (``phase = parked``) and the manifest's window is over →
    ``ccc reboot-resume`` for it (same-boot mode: the restart did not happen);
    still inside its window → waits;
  - same boot, park not finished (an interrupted run) → the park is continued
    (``ccc reboot-park -g``; past its deadline that only records the leftovers ``hard``),
    then resumed as above once the window is over.

* **No open manifest, inside the night window** (``update_window`` in ccc config,
  ``"01:00-06:00"`` local time): the gate — ``AutomaticallyInstallMacOSUpdates = 1`` in
  ``/Library/Preferences/com.apple.SoftwareUpdate`` and a restart-required update pending
  (``softwareupdate --list --no-scan``, an ``Action: restart`` entry, timeout 120 s) — or
  ``-F``. Open: ``tp dispatch hold -U <window end + 1 h> -r "macOS update window"``, then
  ``ccc reboot-park`` with the hold token. A park that fails before writing its manifest
  releases the hold again. No ``tp`` (or a refused hold): the park still runs, without a
  token.

* **No open manifest, outside the window** — nothing (a late wake never parks).

Every run (not ``-n``) appends one JSON line to ``$CCC_HOME/command-center/update-window.log``
(``0600``; rotated to ``.1`` past 1 MiB).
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
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

from . import reboot_park as rp
from . import reboot_resume as rr

#: The hold outlasts the window by this much (a late park still finds it set).
HOLD_GRACE = timedelta(hours=1)
#: ``tp dispatch hold`` refuses an end more than 12 h ahead.
HOLD_MAX = timedelta(hours=12) - timedelta(minutes=1)
HOLD_REASON = "macOS update window"
SOFTWAREUPDATE_TIMEOUT_SEC = 120
SOFTWAREUPDATE_PREFS = "/Library/Preferences/com.apple.SoftwareUpdate"
LOG_MAX_BYTES = 1 << 20

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_RESTART_RE = re.compile(r"Action:\s*restart", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# The window
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Window:
    """A local ``HH:MM-HH:MM`` window; ``start > end`` wraps past midnight."""

    start: time
    end: time

    def __str__(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"

    def contains(self, local: datetime) -> bool:
        now = local.time().replace(tzinfo=None)
        if self.start < self.end:
            return self.start <= now < self.end
        return now >= self.start or now < self.end

    def end_after(self, local: datetime) -> datetime:
        """The first window end strictly after *local* (same tz as *local*)."""
        tz = local.tzinfo
        candidate = datetime.combine(local.date(), self.end, tzinfo=tz)
        if candidate <= local:
            candidate = datetime.combine(local.date() + timedelta(days=1), self.end, tzinfo=tz)
        return candidate


def parse_window(text: str) -> Window:
    """``"01:00-06:00"`` → :class:`Window` (raises ``ValueError``)."""
    match = _WINDOW_RE.match(text or "")
    if not match:
        raise ValueError(f"update_window {text!r} is not HH:MM-HH:MM")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ValueError(f"update_window {text!r} is not a valid time range")
    window = Window(time(h1, m1), time(h2, m2))
    if window.start == window.end:
        raise ValueError(f"update_window {text!r} is empty")
    return window


def restart_pending(listing: str) -> bool:
    """True when ``softwareupdate --list`` output names an update with ``Action: restart``."""
    return bool(_RESTART_RE.search(listing or ""))


# --------------------------------------------------------------------------- #
# Default side effects
# --------------------------------------------------------------------------- #
def _default_window() -> str:
    from . import config

    return str(getattr(config.load_config(), "update_window", "") or "01:00-06:00")


def _default_auto_install() -> tuple[bool, str]:
    """``AutomaticallyInstallMacOSUpdates`` → ``(on, detail)``."""
    try:
        proc = subprocess.run(
            ["/usr/bin/defaults", "read", SOFTWAREUPDATE_PREFS, "AutomaticallyInstallMacOSUpdates"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"defaults failed: {type(exc).__name__}"
    value = (proc.stdout or "").strip()
    if proc.returncode != 0:
        return False, "AutomaticallyInstallMacOSUpdates unset"
    return value == "1", f"AutomaticallyInstallMacOSUpdates = {value}"


def _default_pending() -> tuple[bool, str]:
    """``softwareupdate --list --no-scan`` → ``(restart-required update pending, detail)``."""
    exe = "/usr/sbin/softwareupdate"
    if not os.path.exists(exe):
        exe = shutil.which("softwareupdate") or ""
    if not exe:
        return False, "softwareupdate not found"
    try:
        proc = subprocess.run(
            [exe, "--list", "--no-scan"],
            capture_output=True,
            text=True,
            timeout=SOFTWAREUPDATE_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"softwareupdate timed out after {SOFTWAREUPDATE_TIMEOUT_SEC} s"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"softwareupdate failed: {type(exc).__name__}"
    listing = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if restart_pending(listing):
        return True, "restart-required update pending"
    return False, "no restart-required update pending"


def _default_hold(until: datetime, reason: str) -> tuple[str | None, str]:
    """``tp dispatch hold -U UNTIL -r REASON -j`` → ``(token, detail)``; never raises."""
    exe = shutil.which("tp")
    if not exe:
        return None, "tp not found"
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv
            [
                exe,
                "dispatch",
                "hold",
                "-U",
                until.isoformat(timespec="seconds"),
                "-r",
                reason,
                "-j",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"tp failed: {type(exc).__name__}"
    if proc.returncode != 0:
        last = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, f"refused: {last[-1][:200]}" if last else f"refused: exit {proc.returncode}"
    try:
        token = json.loads(proc.stdout).get("token")
    except (ValueError, AttributeError):
        token = None
    if not token:
        return None, "tp printed no token"
    return str(token), "held"


def _default_park(token: str | None, generation: str) -> dict[str, Any]:
    return rp.park(rp.ParkDeps(), generation=generation, hold_token=token)


def _default_resume(manifest: Path) -> tuple[int, dict[str, Any] | str]:
    """One ``ccc reboot-resume -m`` run → ``(exit status, result or error)``."""
    try:
        return 0, rr.resume(rr.ResumeDeps(), manifest=manifest)
    except rr.NotReady as exc:
        return rr.EXIT_NOT_READY, f"not ready: {exc}"
    except (RuntimeError, ValueError, OSError) as exc:
        return 1, f"error: {exc}"


def _default_log_path() -> Path:
    from . import config

    return config.app_home() / "update-window.log"


@dataclass
class TickDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc update-window`` (replaced wholesale in tests)."""

    window: Callable[[], str] = _default_window
    auto_install: Callable[[], tuple[bool, str]] = _default_auto_install
    pending: Callable[[], tuple[bool, str]] = _default_pending
    hold: Callable[[datetime, str], tuple[str | None, str]] = _default_hold
    release: Callable[[str], str] = rr._default_release  # pylint: disable=protected-access
    park: Callable[[str | None, str], dict[str, Any]] = _default_park
    resume: Callable[[Path], tuple[int, dict[str, Any] | str]] = _default_resume
    boot_id: Callable[[], str] = rp.boot_id
    root: Callable[[], Path] = rp._default_root  # pylint: disable=protected-access
    log_path: Callable[[], Path] = _default_log_path
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    tz: tzinfo | None = None  # None = the system's local zone


# --------------------------------------------------------------------------- #
# The tick
# --------------------------------------------------------------------------- #
def _local(deps: TickDeps, when: datetime) -> datetime:
    return when.astimezone(deps.tz) if deps.tz is not None else when.astimezone()


def _manifest_window_end(deps: TickDeps, window: Window, data: dict[str, Any]) -> datetime | None:
    created = data.get("created_at")
    try:
        when = datetime.fromisoformat(str(created))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return window.end_after(_local(deps, when))


def _resume(deps: TickDeps, path: Path, step: dict[str, Any], dry_run: bool) -> int:
    if dry_run:
        step["result"] = "would resume"
        return 0
    rc, out = deps.resume(path)
    step["rc"] = rc
    if isinstance(out, dict):
        step["result"] = [
            {k: m.get(k) for k in ("generation", "mode", "phase", "counts", "hold_release")}
            for m in out.get("manifests", [])
        ]
    else:
        step["result"] = out
    return rc


@dataclass(frozen=True)
class _Ctx:
    """What one tick decided from: its seams, the window, the local clock and the boot."""

    deps: TickDeps
    window: Window
    now_local: datetime
    boot: str
    dry_run: bool


def _handle_open(ctx: _Ctx, path: Path, data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """One open manifest: resume, continue its park, or wait for its window to end."""
    deps, window, now_local, boot, dry_run = (
        ctx.deps,
        ctx.window,
        ctx.now_local,
        ctx.boot,
        ctx.dry_run,
    )
    gen = str(data.get("generation") or path.stem)
    step: dict[str, Any] = {"generation": gen, "phase": data.get("phase")}
    if boot and data.get("boot_id") and data.get("boot_id") != boot:
        step["action"] = "resume_post_reboot"
        return step, _resume(deps, path, step, dry_run)
    rc = 0
    if data.get("phase") != "parked":
        step["action"] = "continue_park"
        if dry_run:
            step["result"] = "would continue the park"
            return step, 0
        try:
            summary = deps.park(data.get("hold_token"), gen)
            step["park"] = {"phase": summary.get("phase"), "counts": summary.get("counts")}
            data = rp.load_manifest(path)
        except (RuntimeError, ValueError, OSError) as exc:
            step["result"] = f"error: {exc}"
            return step, 1
    end = _manifest_window_end(deps, window, data)
    step["window_end"] = end.isoformat(timespec="minutes") if end else None
    if end is not None and now_local < end:
        step.setdefault("action", "wait")
        step["result"] = "window not over"
        return step, rc
    step["action"] = "resume_same_boot"
    return step, _resume(deps, path, step, dry_run)


def _gate(deps: TickDeps, force: bool) -> tuple[bool, str]:
    if force:
        return True, "forced (-F)"
    on, detail = deps.auto_install()
    if not on:
        return False, detail
    return deps.pending()


def _park_night(
    deps: TickDeps, window: Window, now_local: datetime, record: dict[str, Any], dry_run: bool
) -> int:
    """The gate is open, nothing is parked yet: hold tp, then park everything."""
    until = min(window.end_after(now_local) + HOLD_GRACE, now_local + HOLD_MAX)
    record["hold_until"] = until.isoformat(timespec="seconds")
    if dry_run:
        record["action"] = "would_park"
        return 0
    record["action"] = "park"
    token, detail = deps.hold(until, HOLD_REASON)
    record["hold"] = detail
    generation = rp.new_generation(deps.now())
    record["generation"] = generation
    try:
        summary = deps.park(token, generation)
    except (RuntimeError, ValueError, OSError) as exc:
        record["result"] = f"error: {exc}"
        if token and not rp.manifest_path(deps.root(), generation).exists():
            record["hold_release"] = deps.release(token)  # no manifest will ever release it
        return 1
    record["result"] = {"phase": summary.get("phase"), "counts": summary.get("counts")}
    return 0


def tick(
    deps: TickDeps, *, force: bool = False, dry_run: bool = False
) -> tuple[int, dict[str, Any]]:
    """One tick → ``(exit status, the JSON record)``."""
    now = deps.now()
    now_local = _local(deps, now)
    record: dict[str, Any] = {
        "at": now_local.isoformat(timespec="seconds"),
        "force": force,
        "dry_run": dry_run,
    }
    try:
        window = parse_window(deps.window())
    except ValueError as exc:
        record.update(action="error", result=str(exc))
        return 1, record
    boot = deps.boot_id()
    record.update(window=str(window), in_window=window.contains(now_local), boot_id=boot)
    ctx = _Ctx(deps, window, now_local, boot, dry_run)
    opened = rr.open_manifests(deps.root())
    if opened:
        return _reconcile(ctx, opened, record), record
    return _no_manifest(ctx, force, record), record


def _reconcile(ctx: _Ctx, opened: list[tuple[Path, dict[str, Any]]], record: dict[str, Any]) -> int:
    """Open manifests exist: handle each, never park."""
    record["action"] = "reconcile"
    steps, codes = [], []
    for path, data in opened:
        step, rc = _handle_open(ctx, path, data)
        steps.append(step)
        codes.append(rc)
    record["manifests"] = steps
    if rr.EXIT_NOT_READY in codes:
        return rr.EXIT_NOT_READY
    return 1 if any(codes) else 0


def _no_manifest(ctx: _Ctx, force: bool, record: dict[str, Any]) -> int:
    """Nothing parked: park only inside the window with the gate open."""
    if not record["in_window"]:
        record.update(action="idle", result="outside the window")
        return 0
    if not ctx.boot:
        record.update(action="error", result="cannot read the boot id — nothing parked")
        return 1
    gate, detail = _gate(ctx.deps, force)
    record["gate"] = detail
    if not gate:
        record.update(action="idle", result="gate closed")
        return 0
    return _park_night(ctx.deps, ctx.window, ctx.now_local, record, ctx.dry_run)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def append_log(path: Path, record: dict[str, Any]) -> None:
    """Append *record* as one JSON line (``0600``; rotated to ``.1`` past 1 MiB)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, rp.FILE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _human(record: dict[str, Any]) -> str:
    head = "dry run — " if record.get("dry_run") else ""
    where = "in" if record.get("in_window") else "outside"
    line = f"{head}update-window {record.get('window', '?')} ({where}): {record.get('action')}"
    if record.get("gate"):
        line += f" — gate: {record['gate']}"
    if isinstance(record.get("result"), str):
        line += f" — {record['result']}"
    lines = [line]
    if record.get("hold"):
        lines.append(f"  tp hold until {record.get('hold_until')}: {record['hold']}")
    if isinstance(record.get("result"), dict):
        lines.append(f"  park {record.get('generation')}: {record['result']}")
    for m in record.get("manifests", []):
        lines.append(f"  {m['generation']} [{m.get('phase')}] {m.get('action')}: {m.get('result')}")
    return "\n".join(lines)


def run(args: argparse.Namespace, deps: TickDeps | None = None) -> int:
    """``ccc update-window`` entry point."""
    deps = deps or TickDeps()
    rc, record = tick(deps, force=args.force, dry_run=args.dry_run)
    record["rc"] = rc
    if not args.dry_run:
        try:
            append_log(deps.log_path(), record)
        except OSError as exc:
            print(f"warning: cannot write the update-window log: {exc}", file=sys.stderr)
    if args.json:
        print(json.dumps(record, indent=2, ensure_ascii=False, default=str))
    else:
        print(_human(record))
    return rc
