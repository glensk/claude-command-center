#!/usr/bin/env python3
"""``ccc update-window`` — the time-aware tick that parks sessions for a macOS update night.

tp#3247 B5. Run every 30 min and at login by the ``<prefix>.ccc-update-window`` launchd
agent (``ccc install-update-window``). One run decides from the clock, the boot id and the
open ``ccc reboot-park`` manifests:

* **An open manifest exists** (any time) — never parks again:

  - boot ids not comparable (:func:`reboot_park.compare_boots`: one unreadable, or an old
    ``kern.boottime`` value) → an error for it (exit 1), the manifest unchanged;
  - boot id changed → ``ccc reboot-resume`` for it (post-reboot mode); once its hold is
    released, the commands of a night drill generation's requeued fixture launches are
    named, none is started (``update_window_drill.relaunch_fixtures``, tp#3247 B11x);
  - same boot, park finished (``phase = parked``) and the manifest's window is over →
    ``ccc reboot-resume`` for it (same-boot mode: the restart did not happen);
    still inside its window → rescans the registry (B5d): a session started after the
    first inventory and before the manifest's deadline is parked by continuing the same
    generation (same deadline, same token); one found after the deadline is a coverage
    failure; then waits;
  - same boot, park not finished (an interrupted run) → the park is continued
    (``ccc reboot-park -g``; past its deadline that only records the leftovers ``hard``),
    then resumed as above once the window is over.

  A park or resume that runs in another process is waited for (``wait``), never an error. A
  ``reopen_idle`` manifest (``ccc prepare-restart``) whose resume has begun is only resumed
  further, never parked, rescanned or polled again (:func:`reboot_park.resume_begun`).

* **No open manifest, inside the night window** (``update_window`` in ccc config,
  ``"01:00-06:00"`` local time): the gate — ``AutomaticallyInstallMacOSUpdates = 1`` in
  ``/Library/Preferences/com.apple.SoftwareUpdate`` and a restart-required update pending
  (``softwareupdate --list --no-scan``, an ``Action: restart`` entry, timeout 120 s) — or
  ``-F``. Open: ``tp dispatch hold -U <window end + 1 h> -r "macOS update window"``, then
  ``ccc reboot-park`` with the hold token. A park (``-F`` included) REQUIRES the hold: no
  ``tp`` or a refused hold = no park, action ``hold_refused`` (exit 1). The window, its end
  and the hold end are recorded in the new manifest (beside its deadline and token), so a
  retry never extends them. Once the manifest is durable, the headless executors are asked
  to checkpoint their running work (:mod:`reboot_headless`: the headless park ledger, each
  request's parsed outcome saved in the manifest before the next request), and the ledger
  is polled while the interactive park runs (at most every :data:`POLL_SEC`, once more after
  its finish) and by every later tick of the open generation inside its window. A park that
  fails before writing its manifest releases the hold again.

**``headless_ready``** (tp#3247 B9b): every tick that parked, continued or polled a
generation reports its final ledger readout — ``headless`` (``headless_ready``, the
entries' ids and proven outcomes, the coverage failures; no token, prompt or capsule
content) and ``headless_ready`` itself, at the top for a new park and on the manifest step
otherwise. True only when every census entry is done by a proven outcome (checkpoint plus
exit, normal completion, lease return) and nothing is uncovered; the night drill (B12a)
gates the restart on it.

* **No open manifest, outside the window** — no park (a late wake never parks). Within
  :data:`EVENING_LEAD` before the window opens, the **evening warning** (tp#3247 B10a): only
  with the gate open (auto-install on and a restart pending, or a drill armed:
  ``TickDeps.drill_armed``) the iTerm probe runs (:func:`probe_iterm`); an unresponsive
  iTerm (any failure but ``app_absent``, a probe timeout included) sends at most one
  notification per night (:data:`WARNING_TEXT`; the once-per-night marker
  ``iterm-warning.json`` beside the log is written before the send).

**The park mode** (tp#3247 B10a): inside the window, after the hold and before the park, the
same probe decides the MODE, never whether the night runs. An unresponsive iTerm parks
degraded: the new manifest records ``iterm_unresponsive`` (the probe's outcome, failing
stage and error), :mod:`reboot_park` types nothing and sends no SIGTERM, while the Stop-hook
claim, the headless checkpoints, the deadline salvage and the hold all stay; one
notification (:data:`DEGRADED_TEXT`). ``app_absent`` parks normally. Only the night drill
(B12a) turns an unresponsive probe into a shutdown veto.

Every real tick (not ``-n``), open manifest or not, then drains tp's reboot reservation
release queue once, bounded (``reservation_cleanup`` in the log line; tp#3247 B5i).

**Coverage failures** (``coverage_failures`` in the log line): a gate probe or headless
census that failed, the headless ledger's open coverage failures of its last poll (a failed
request or status read, an ``unresolved`` worker, a box launch no worker carries, a local
``tp drive -p`` child), a late wake (no tick for more
than :data:`LATE_GAP` across the window opening) and a session discovered after the
deadline.

Every run (not ``-n``) appends one JSON line to ``$CCC_HOME/command-center/update-window.log``
(``0600``; rotated to ``.1`` past 1 MiB).
"""

# One module per update-window tick (decide + park + resume + report).
# pylint: disable=too-many-lines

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
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

from . import job_outcome, tp_database
from . import reboot_headless as rh
from . import reboot_park as rp
from . import reboot_resume as rr

#: Two missed 30-min ticks plus slack: a longer gap across the window opening = late wake.
LATE_GAP = timedelta(minutes=65)
#: The hold outlasts the window by this much (a late park still finds it set).
HOLD_GRACE = timedelta(hours=1)
#: ``tp dispatch hold`` refuses an end more than 12 h ahead.
HOLD_MAX = timedelta(hours=12) - timedelta(minutes=1)
HOLD_REASON = "macOS update window"
#: Another process parks or resumes the generation right now: this tick only waits.
WAITING = "waiting"
SOFTWAREUPDATE_TIMEOUT_SEC = 120
SOFTWAREUPDATE_PREFS = "/Library/Preferences/com.apple.SoftwareUpdate"
#: The headless ledger is polled at most this often while the interactive park runs.
POLL_SEC = 60.0
LOG_MAX_BYTES = 1 << 20

#: The evening warning's probe runs only this long before the window opens.
EVENING_LEAD = timedelta(hours=6)
#: Hard bound on one iTerm probe (its stages are bounded too); no answer = unresponsive.
PROBE_TIMEOUT_SEC = 45.0
#: The evening warning's once-per-night marker, beside the log.
WARN_MARKER = "iterm-warning.json"
#: Probe outcomes that do not degrade the park (``app_absent``: nothing to type into).
#: The probe outcome under a non-iTerm launcher (tp#3467 B9): iTerm2 is not asked at all.
PROBE_NOT_ITERM = "not_iterm"
PROBE_FINE = frozenset({"ok", "app_absent", PROBE_NOT_ITERM})
#: ``-p`` / ``-P`` name an iTerm fixture pane / scratch agent: refused (exit 2) under Ghostty.
ITERM_FIXTURE_REFUSAL = 'iTerm fixture flags need launcher = "iterm"'
#: ``-D`` under ``launcher = "term-open"`` when its probe names neither Ghostty nor iTerm2
#: (tp#3467 B8d): no diagnose is guessed, iTerm's least of all.
TERM_OPEN_UNKNOWN_REFUSAL = (
    "term-open probe -j named no terminal ccc can diagnose (ghostty or iterm2); "
    "run `term-open probe -j` to see why"
)
WARNING_TEXT = (
    "iTerm2 is not answering Apple events; tonight's park cannot type into its tabs. "
    "Park first (`ccc reboot-park`), then restart iTerm2 — restarting it now ends every "
    "session in its tabs without a handoff."
)
DEGRADED_TEXT = (
    "iTerm2 is not answering Apple events: tonight's park runs degraded — nothing typed, "
    "no session closed; sessions are asked by their Stop hook or salvaged at the deadline."
)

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

    def start_after(self, local: datetime) -> datetime:
        """The first window opening strictly after *local* (same tz as *local*)."""
        tz = local.tzinfo
        candidate = datetime.combine(local.date(), self.start, tzinfo=tz)
        if candidate <= local:
            candidate = datetime.combine(local.date() + timedelta(days=1), self.start, tzinfo=tz)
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


def _default_auto_install() -> tuple[bool | None, str]:
    """``AutomaticallyInstallMacOSUpdates`` → ``(on, detail)``; ``None`` = probe failed."""
    try:
        proc = subprocess.run(
            ["/usr/bin/defaults", "read", SOFTWAREUPDATE_PREFS, "AutomaticallyInstallMacOSUpdates"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"defaults failed: {type(exc).__name__}"
    value = (proc.stdout or "").strip()
    if proc.returncode != 0:
        return False, "AutomaticallyInstallMacOSUpdates unset"
    return value == "1", f"AutomaticallyInstallMacOSUpdates = {value}"


def _default_pending() -> tuple[bool | None, str]:
    """``softwareupdate --list --no-scan`` → ``(restart-required update pending, detail)``;
    ``None`` = the probe failed."""
    exe = "/usr/sbin/softwareupdate"
    if not os.path.exists(exe):
        exe = shutil.which("softwareupdate") or ""
    if not exe:
        return None, "softwareupdate not found"
    try:
        proc = subprocess.run(
            [exe, "--list", "--no-scan"],
            capture_output=True,
            text=True,
            timeout=SOFTWAREUPDATE_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"softwareupdate timed out after {SOFTWAREUPDATE_TIMEOUT_SEC} s"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"softwareupdate failed: {type(exc).__name__}"
    listing = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if restart_pending(listing):
        return True, "restart-required update pending"
    return False, "no restart-required update pending"


def _default_hold(until: datetime, reason: str) -> tuple[str | None, str]:
    """``tp dispatch hold -U UNTIL -r REASON -j`` → ``(token, detail)``; never raises."""
    proc, error = rr.run_tp_hold("-U", until.isoformat(timespec="seconds"), "-r", reason)
    if proc is None:
        return None, error
    if proc.returncode != 0:
        if tp_database.missing(proc.returncode, proc.stdout, proc.stderr):
            return None, tp_database.MISSING
        last = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, f"refused: {last[-1][:200]}" if last else f"refused: exit {proc.returncode}"
    try:
        token = json.loads(proc.stdout).get("token")
    except (ValueError, AttributeError):
        token = None
    if not token:
        return None, "tp printed no token"
    return str(token), "held"


#: ``on_open`` / ``on_pass`` of :func:`reboot_park.park`: once the manifest is durable /
#: after every park pass.
OnOpen = Callable[[Path, dict[str, Any]], None]


def _default_park(
    token: str | None,
    generation: str,
    fields: dict[str, Any] | None,
    on_open: OnOpen | None,
    on_pass: OnOpen | None = None,
) -> dict[str, Any]:
    return rp.park(
        rp.ParkDeps(),
        generation=generation,
        hold_token=token,
        fields=fields,
        on_open=on_open,
        on_pass=on_pass,
        idle=False,  # running sessions only: a cold one stays cold (tp#3247 A3)
    )


def _default_live_sessions() -> list[str]:
    """The UUIDs of every live interactive Claude session (the park's own filter)."""
    bridge = rp.ParkDeps().bridge()
    return sorted(s.session_id for s in bridge.discover() if rp.interactive_claude(s))


def _default_resume(manifest: Path) -> tuple[int, dict[str, Any] | str]:
    """One ``ccc reboot-resume -m`` run → ``(exit status, result or error)``. A terminal that
    is not ready still has a result: what was settled without it."""
    try:
        result = rr.resume(rr.ResumeDeps(), manifest=manifest)
        errors = [m["error"] for m in result["manifests"] if m["error"]]
        if errors:
            return 1, f"error: {'; '.join(errors)}"
        return (rr.EXIT_NOT_READY if result.get("not_ready") else 0), result
    except rp.ParkBusy as exc:
        return 0, f"{WAITING}: {exc}"
    except (RuntimeError, ValueError, OSError) as exc:
        return 1, f"error: {exc}"


def _default_drain() -> dict[str, Any]:
    """One bounded pass over tp's reboot reservation release queue (tp#3247 B5i)."""
    from .reboot_reservations import Reservations

    return rr.drain_reservations(Reservations())


def _probe_record(record: dict[str, Any]) -> dict[str, Any]:
    """A diagnose record → ``outcome``, ``ok``, the first failing ``stage`` and its ``error``."""
    probe_outcome = str(record.get("outcome") or "probe_failed")
    failed: dict[str, Any] = next((s for s in record.get("stages") or [] if not s.get("ok")), {})
    out: dict[str, Any] = {"outcome": probe_outcome, "ok": probe_outcome == "ok"}
    if failed:
        out["stage"] = failed.get("stage")
        out["error"] = str(failed.get("error") or failed.get("meaning") or "")[:200]
    out["unresponsive"] = probe_outcome not in PROBE_FINE
    return out


def probe_iterm(
    diagnose: Callable[[], dict[str, Any]] | None = None,
    timeout: float = PROBE_TIMEOUT_SEC,
) -> dict[str, Any]:
    """:func:`iterm_diagnose.diagnose` (no pane) under a hard *timeout*; fails closed: a probe
    that raises or does not answer in time counts as unresponsive."""
    if diagnose is None:
        from . import iterm_diagnose  # pylint: disable=import-outside-toplevel

        diagnose = iterm_diagnose.diagnose
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["record"] = diagnose()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            box["error"] = f"{type(exc).__name__}: {exc}"[:200]

    worker = threading.Thread(target=work, name="iterm-probe", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return {
            "outcome": "probe_timeout",
            "ok": False,
            "stage": "timeout",
            "error": f"no answer within {timeout:g} s",
            "unresponsive": True,
        }
    if "record" not in box or not isinstance(box["record"], dict):
        error = box.get("error") or "no diagnose record"
        return {
            "outcome": "probe_failed",
            "ok": False,
            "stage": "probe",
            "error": error,
            "unresponsive": True,
        }
    return _probe_record(box["record"])


def _default_probe() -> dict[str, Any]:
    """:func:`probe_iterm`, or :data:`PROBE_NOT_ITERM` (fine) when the launcher is not iTerm2:
    the park then types through the launcher and never imports ``iterm_diagnose``."""
    from . import terminal

    if not terminal.iterm_launcher():
        return {"outcome": PROBE_NOT_ITERM, "ok": True, "unresponsive": False}
    return probe_iterm()


def _default_notify(message: str) -> None:
    """ONE push through the push hook, else the configured desktop channels."""
    from . import codex_login, config  # pylint: disable=import-outside-toplevel
    from .notify import notify  # pylint: disable=import-outside-toplevel

    if codex_login._push(message, Path.home()):  # pylint: disable=protected-access
        return
    notify("ccc update-window", message, list(config.load_config().notify))


#: The night drill's state dir under the ccc home and its arming record (tp#3247 B12a).
DRILL_DIR = "update-window-drill"
DRILL_ARMED = "armed.json"


def drill_armed(path: Path, today: str) -> bool:
    """The drill arming at *path* is live: not disarmed, its night (``date``) today or later."""
    try:
        armed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(armed, dict) or armed.get("disarmed_at"):
        return False
    return str(armed.get("date") or "") >= today


def _default_drill_armed() -> bool:
    """Is the night drill armed (``ccc update-window-drill -a``, tp#3247 B12a)?"""
    from . import config  # pylint: disable=import-outside-toplevel

    path = config.app_home() / DRILL_DIR / DRILL_ARMED
    return drill_armed(path, datetime.now().astimezone().date().isoformat())


def _default_drill_relaunch(generation: str) -> dict[str, Any] | None:
    """tp#3247 B11x: the commands of the night drill's requeued fixture launches
    (``None``: *generation* is no drill generation)."""
    from . import update_window_drill  # pylint: disable=import-outside-toplevel,cyclic-import

    return update_window_drill.relaunch_fixtures(update_window_drill.DrillDeps(), generation)


def _default_drill_follow() -> dict[str, Any] | None:
    from . import update_window_drill  # pylint: disable=import-outside-toplevel,cyclic-import

    return update_window_drill.follow_fixtures(update_window_drill.DrillDeps())


def _default_log_path() -> Path:
    from . import config

    return config.app_home() / "update-window.log"


@dataclass
class TickDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc update-window`` (replaced wholesale in tests)."""

    window: Callable[[], str] = _default_window
    auto_install: Callable[[], tuple[bool | None, str]] = _default_auto_install
    pending: Callable[[], tuple[bool | None, str]] = _default_pending
    hold: Callable[[datetime, str], tuple[str | None, str]] = _default_hold
    release: Callable[[str], str] = rr._default_release  # pylint: disable=protected-access
    park: Callable[
        [str | None, str, dict[str, Any] | None, OnOpen | None, OnOpen | None], dict[str, Any]
    ] = _default_park
    live_sessions: Callable[[], list[str]] = _default_live_sessions
    headless: rh.HeadlessDeps = field(default_factory=rh.HeadlessDeps)
    resume: Callable[[Path], tuple[int, dict[str, Any] | str]] = _default_resume
    boot_id: Callable[[], str] = rp.boot_id
    root: Callable[[], Path] = rp._default_root  # pylint: disable=protected-access
    log_path: Callable[[], Path] = _default_log_path
    drain_reservations: Callable[[], dict[str, Any]] = _default_drain
    #: tp#3247 B10a: the iTerm probe, the notification and the drill's arming.
    probe: Callable[[], dict[str, Any]] = _default_probe
    notify: Callable[[str], None] = _default_notify
    drill_armed: Callable[[], bool] = _default_drill_armed
    #: tp#3247 B11x: the drill generation's requeued fixture launches, named after a restart
    #: and read again by later ticks.
    drill_relaunch: Callable[[str], dict[str, Any] | None] = _default_drill_relaunch
    drill_follow: Callable[[], dict[str, Any] | None] = _default_drill_follow
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    tz: tzinfo | None = None  # None = the system's local zone


# --------------------------------------------------------------------------- #
# The tick
# --------------------------------------------------------------------------- #
def _local(deps: TickDeps, when: datetime) -> datetime:
    return when.astimezone(deps.tz) if deps.tz is not None else when.astimezone()


def _parse_instant(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _manifest_window_end(deps: TickDeps, window: Window, data: dict[str, Any]) -> datetime | None:
    """The recorded window end (B5d); a manifest without one: the config window after its
    creation."""
    recorded = _parse_instant(data.get("window_end")) if data.get("window_end") else None
    if recorded is not None:
        return _local(deps, recorded)
    created = _parse_instant(data.get("created_at"))
    if created is None:
        return None
    return window.end_after(_local(deps, created))


def _coverage(record: dict[str, Any], kind: str, detail: str) -> None:
    record.setdefault("coverage_failures", []).append({"kind": kind, "detail": detail})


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
        if out.get("not_ready"):
            step["not_ready"] = out["not_ready"]
    else:
        step["result"] = out
        if out.startswith(WAITING):
            step["action"] = "wait"
    return rc


@dataclass(frozen=True)
class _Ctx:
    """What one tick decided from: its seams, the window, the local clock and the boot."""

    deps: TickDeps
    window: Window
    now_local: datetime
    boot: str
    dry_run: bool
    record: dict[str, Any]
    #: The headless ledger's last poll per generation: ``at``, ``readout``, ``failures``.
    polls: dict[str, dict[str, Any]] = field(default_factory=dict)


def _poll(ctx: _Ctx, path: Path, data: dict[str, Any]) -> None:
    """One headless ledger pass over *data* (saved), remembered as the generation's last."""
    gen = str(data.get("generation") or path.stem)

    def save() -> None:
        rp.write_manifest(path, data)

    try:
        failures = rh.checkpoint(ctx.deps.headless, data, gen, save)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        failures = [f"headless ledger crashed: {type(exc).__name__}: {exc}"[:300]]
        data.setdefault("headless", {})["readout"] = {
            "generation": gen,
            "headless_ready": False,
            "entries": [],
            "coverage_failures": failures,
        }
    save()
    ctx.polls[gen] = {
        "at": ctx.deps.now(),
        "readout": data["headless"]["readout"],
        "failures": failures,
    }


def _headless_hooks(ctx: _Ctx) -> tuple[OnOpen, OnOpen]:
    """The park's ``on_open`` (a ledger pass) and ``on_pass`` (a pass every POLL_SEC)."""

    def on_pass(path: Path, data: dict[str, Any]) -> None:
        last = ctx.polls.get(str(data.get("generation") or path.stem))
        if last and (ctx.deps.now() - last["at"]).total_seconds() < POLL_SEC:
            return
        _poll(ctx, path, data)

    def on_open(path: Path, data: dict[str, Any]) -> None:
        _poll(ctx, path, data)

    return on_open, on_pass


def _final_poll(ctx: _Ctx, path: Path) -> None:
    """After the park returned: one more ledger pass under the park lock (a parker holding
    the lock: the last pass inside the park stands)."""
    try:
        with rp.park_lock(path.parent):
            data = rp.load_manifest(path)
            if not rp.resume_begun(data):
                _poll(ctx, path, data)
    except (RuntimeError, ValueError, OSError):
        pass


def _readout(ctx: _Ctx, gen: str, into: dict[str, Any]) -> None:
    """*gen*'s last ledger readout into *into*; its failures into the record once."""
    last = ctx.polls.get(gen)
    if last is None:
        return
    into["headless"] = last["readout"]
    into["headless_ready"] = bool(last["readout"].get("headless_ready"))
    for detail in last["failures"]:
        _coverage(ctx.record, "headless", detail)


def _run_park(ctx: _Ctx, step: dict[str, Any], token: str | None, gen: str) -> int:
    """Continue the park of generation *gen* (its recorded deadline, token and window)."""
    try:
        summary = ctx.deps.park(token, gen, None, *_headless_hooks(ctx))
    except rp.ParkBusy as exc:
        step.update(action="wait", result=f"{WAITING}: {exc}")
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        step["result"] = f"error: {exc}"
        return 1
    step["park"] = {"phase": summary.get("phase"), "counts": summary.get("counts")}
    return 0


def _record_late(ctx: _Ctx, path: Path, data: dict[str, Any], late: list[str]) -> None:
    """Sessions found after the deadline: a coverage failure each, once per generation."""
    seen = set(data.get("late_after_deadline") or ())
    fresh = [sid for sid in late if sid not in seen]
    for sid in fresh:
        _coverage(
            ctx.record,
            "late_session",
            f"{sid} discovered after the deadline {data.get('deadline_at')} — not parked",
        )
    if not fresh or ctx.dry_run:
        return
    try:
        with rp.park_lock(path.parent):
            current = rp.load_manifest(path)
            if rp.resume_begun(current):
                return
            merged = set(current.get("late_after_deadline") or ()) | set(fresh)
            current["late_after_deadline"] = sorted(merged)
            rp.write_manifest(path, current)
    except (RuntimeError, ValueError, OSError):
        pass  # a parker holds it: the next tick records them


def _woken(path: Path, data: dict[str, Any]) -> list[str]:
    """``idle_skipped`` sessions whose Stop hook claimed the park request since: they work
    again, and the continued park promotes them (tp#3247 A3)."""
    gen = str(data.get("generation") or path.stem)
    return [
        str(e.get("session_id"))
        for e in data.get("entries", [])
        if e.get("state") == rp.ST_IDLE_SKIPPED
        and rp.claim_owner(path.parent, gen, str(e.get("session_id"))) == rp.OWNER_STOP_HOOK
    ]


def _rescan(ctx: _Ctx, path: Path, data: dict[str, Any], step: dict[str, Any]) -> int:
    """A parked generation inside its window: park sessions started since its inventory."""
    try:
        live = ctx.deps.live_sessions()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _coverage(ctx.record, "probe", f"session registry unreadable: {type(exc).__name__}")
        return 0
    only = set(data.get("only") or ())
    known = {str(e.get("session_id")) for e in data.get("entries", [])}
    late = [sid for sid in live if sid not in known and (not only or sid in only)]
    woken = _woken(path, data)
    if woken:
        step["woken_sessions"] = woken
    late += woken
    if not late:
        return 0
    step["late_sessions"] = late
    deadline = _parse_instant(data.get("deadline_at"))
    if deadline is None or ctx.deps.now() >= deadline:
        _record_late(ctx, path, data, late)
        return 0
    step["action"] = "rescan_park"
    if ctx.dry_run:
        step["result"] = "would park the late sessions"
        return 0
    return _run_park(ctx, step, data.get("hold_token"), str(data.get("generation") or path.stem))


def _handle_open(  # pylint: disable=too-many-return-statements  # one per situation
    ctx: _Ctx, path: Path, data: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """One open manifest: resume, continue its park, rescan, or wait for its window to end."""
    deps, now_local, dry_run = ctx.deps, ctx.now_local, ctx.dry_run
    gen = str(data.get("generation") or path.stem)
    step: dict[str, Any] = {"generation": gen, "phase": data.get("phase")}
    relation = rp.compare_boots(data.get("boot_id"), ctx.boot)
    if relation == rp.BOOT_UNKNOWN:
        reason = rp.boot_unknown_reason(data.get("boot_id"), ctx.boot)
        step.update(action="error", result=reason, rc=1)
        return step, 1
    if relation == rp.BOOT_OTHER:
        step["action"] = "resume_post_reboot"
        rc = _resume(deps, path, step, dry_run)
        if not dry_run:
            _drill_relaunch(ctx, gen, step)
        return step, rc
    if rp.resume_begun(data):
        step["action"] = "resume_same_boot"
        return step, _resume(deps, path, step, dry_run)
    rc = 0
    if data.get("phase") != "parked":
        step["action"] = "continue_park"
        if dry_run:
            step["result"] = "would continue the park"
            return step, 0
        rc = _run_park(ctx, step, data.get("hold_token"), gen)
        if rc or step["action"] == "wait":
            return step, rc
        data = rp.load_manifest(path)
    end = _manifest_window_end(deps, ctx.window, data)
    step["window_end"] = end.isoformat(timespec="minutes") if end else None
    if end is not None and now_local < end:
        if "action" not in step:
            rc = _rescan(ctx, path, data, step)
        if not dry_run:
            _final_poll(ctx, path)
        step.setdefault("action", "wait")
        step.setdefault("result", "window not over")
        return step, rc
    step["action"] = "resume_same_boot"
    return step, _resume(deps, path, step, dry_run)


def _drill_relaunch(ctx: _Ctx, gen: str, step: dict[str, Any]) -> None:
    """tp#3247 B11x: after the changed-boot reconciliation released the hold of *gen*, the
    night drill names the commands of its requeued fixture launches; it starts none. Never
    on the same boot."""
    results = step.get("result")
    released = isinstance(results, list) and any(
        isinstance(m, dict)
        and m.get("generation") == gen
        and isinstance(m.get("hold_release"), str)
        and rr.release_terminal(m["hold_release"])
        for m in results
    )
    if not released:
        return
    try:
        out = ctx.deps.drill_relaunch(gen)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        out = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    if out is not None:
        step["drill_relaunch"] = out


def _drill_follow(ctx: _Ctx) -> None:
    """What became of the drill launches an earlier tick named: that tick finished their
    manifest, so no reconciliation reads them again."""
    try:
        out = ctx.deps.drill_follow()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        out = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    if out is not None:
        ctx.record["drill_relaunch"] = out


def _gate(deps: TickDeps, force: bool, record: dict[str, Any]) -> tuple[bool, str]:
    if force:
        return True, "forced (-F)"
    on, detail = deps.auto_install()
    if on is None:
        _coverage(record, "probe", detail)
    if not on:
        return False, detail
    pending, detail = deps.pending()
    if pending is None:
        _coverage(record, "probe", detail)
    return bool(pending), detail


def _park_night(ctx: _Ctx) -> int:
    """The gate is open, nothing is parked yet: hold tp (required), then park everything."""
    window, now_local, record = ctx.window, ctx.now_local, ctx.record
    window_end = window.end_after(now_local)
    until = min(window_end + HOLD_GRACE, now_local + HOLD_MAX)
    record["hold_until"] = until.isoformat(timespec="seconds")
    if ctx.dry_run:
        record["action"] = "would_park"
        return 0
    fields = {"window": str(window), "window_end": window_end.isoformat(timespec="seconds")}
    return _hold_and_park(ctx, until, HOLD_REASON, fields)


def _hold_and_park(
    ctx: _Ctx, until: datetime, reason: str, fields: dict[str, Any], *, attended: bool = False
) -> int:
    """Take the hold until *until* (none = nothing parked), then park a new generation whose
    manifest records *fields*; the headless ledger runs along. An *attended* park goes on
    without a hold where tp has no database (:mod:`tp_database`): the manifest then records
    :data:`reboot_resume.HOLD_NOTE` in place of a hold."""
    deps, record = ctx.deps, ctx.record
    record["hold_until"] = until.isoformat(timespec="seconds")
    token, detail = deps.hold(until, reason)
    record["hold"] = detail
    if token:
        fields = {**fields, "hold_until": record["hold_until"]}
    elif attended and detail == tp_database.MISSING:
        del record["hold_until"]
        fields = {**fields, rr.HOLD_NOTE: f"none taken: {detail}"}
    else:
        record.update(action="hold_refused", result="no park without the tp dispatch hold")
        return 1
    record["action"] = "park"
    generation = rp.new_generation(deps.now())
    record["generation"] = generation
    _park_mode(ctx, fields)
    try:
        summary = deps.park(token, generation, fields, *_headless_hooks(ctx))
    except (RuntimeError, ValueError, OSError) as exc:
        record["result"] = f"error: {exc}"
        if token and not rp.manifest_path(deps.root(), generation).exists():
            record["hold_release"] = deps.release(token)  # no manifest will ever release it
        _readout(ctx, generation, record)
        return 1
    record["result"] = {"phase": summary.get("phase"), "counts": summary.get("counts")}
    _final_poll(ctx, rp.manifest_path(deps.root(), generation))
    _readout(ctx, generation, record)
    return 0


def attended_park(
    deps: TickDeps, window_end: datetime, reason: str, fields: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """``ccc prepare-restart``: the night's hold-and-park step by day, *window_end* recorded →
    ``(exit status, record)``."""
    now, end = _local(deps, deps.now()), _local(deps, window_end)
    window = Window(now.time(), end.time())
    record: dict[str, Any] = {"at": now.isoformat(timespec="seconds")}
    ctx = _Ctx(deps, window, now, deps.boot_id(), False, record)
    fields = {"window": str(window), "window_end": end.isoformat(timespec="seconds"), **fields}
    return _hold_and_park(ctx, end + HOLD_GRACE, reason, fields, attended=True), record


def poll_headless(deps: TickDeps, path: Path) -> None:
    """One more headless ledger pass over the parked manifest *path* (under the park lock)."""
    now = _local(deps, deps.now())
    _final_poll(_Ctx(deps, Window(now.time(), now.time()), now, "", False, {}), path)


def _probe(ctx: _Ctx) -> dict[str, Any]:
    """The iTerm probe (a crashing seam counts as unresponsive), recorded as ``iterm``."""
    try:
        probe = dict(ctx.deps.probe())
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        probe = {"outcome": "probe_failed", "ok": False, "stage": "probe"}
        probe["error"] = f"{type(exc).__name__}: {exc}"[:200]
    probe["unresponsive"] = str(probe.get("outcome")) not in PROBE_FINE
    ctx.record["iterm"] = probe
    return probe


def _notify(ctx: _Ctx, message: str, key: str) -> None:
    try:
        ctx.deps.notify(message)
        ctx.record[key] = "sent"
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        ctx.record[key] = f"send failed: {type(exc).__name__}"


def _park_mode(ctx: _Ctx, fields: dict[str, Any]) -> None:
    """The probe decides the park MODE: unresponsive = degraded (recorded, one notice)."""
    probe = _probe(ctx)
    if not probe["unresponsive"]:
        ctx.record["park_mode"] = "normal"
        return
    ctx.record["park_mode"] = "degraded"
    fields[rp.ITERM_UNRESPONSIVE] = {
        "outcome": probe.get("outcome"),
        "stage": probe.get("stage"),
        "error": probe.get("error"),
        "at": ctx.deps.now().isoformat(timespec="seconds"),
    }
    _notify(ctx, DEGRADED_TEXT, "iterm_notice")


def _warned_night(path: Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("night") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _write_marker(path: Path, night: str, at: str) -> None:
    """The once-per-night marker, atomically (``mkstemp`` + ``os.replace``, ``0600``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"night": night, "at": at}, stream)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _warn_gate(deps: TickDeps) -> bool:
    """The evening warning's gate: a drill armed, or auto-install on with a restart pending
    (no coverage failure outside the window)."""
    try:
        if deps.drill_armed():
            return True
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
    on, _ = deps.auto_install()
    if not on:
        return False
    pending, _ = deps.pending()
    return bool(pending)


def _evening(ctx: _Ctx) -> None:
    """Before the window opens: warn once per night that iTerm will not take the park."""
    opening = ctx.window.start_after(ctx.now_local)
    if ctx.dry_run or opening - ctx.now_local > EVENING_LEAD:
        return
    night = opening.date().isoformat()
    marker = ctx.deps.log_path().with_name(WARN_MARKER)
    if _warned_night(marker) == night:
        ctx.record["iterm_warning"] = "already sent tonight"
        return
    if not _warn_gate(ctx.deps):
        return
    if not _probe(ctx)["unresponsive"]:
        return
    try:
        _write_marker(marker, night, ctx.record["at"])
    except OSError as exc:
        ctx.record["iterm_warning"] = f"not sent: marker unwritable ({type(exc).__name__})"
        return
    _notify(ctx, WARNING_TEXT, "iterm_warning")


def _last_tick(path: Path) -> datetime | None:
    """The ``at`` of the log's last line (``None``: no log, or unreadable)."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 8192))
            lines = stream.read().decode("utf-8", "replace").strip().splitlines()
        return _parse_instant(json.loads(lines[-1]).get("at")) if lines else None
    except (OSError, ValueError, AttributeError):
        return None


def _check_late_wake(ctx: _Ctx) -> None:
    """No tick for more than :data:`LATE_GAP` across the window opening = a late wake."""
    try:
        prev = _last_tick(ctx.deps.log_path())
    except OSError:
        return
    if prev is None:
        return
    prev_local = _local(ctx.deps, prev)
    if ctx.now_local - prev_local <= LATE_GAP:
        return
    opening = ctx.window.start_after(prev_local)
    if opening <= ctx.now_local:
        _coverage(
            ctx.record,
            "late_wake",
            f"no tick from {prev_local.isoformat(timespec='minutes')} to "
            f"{ctx.now_local.isoformat(timespec='minutes')} across the window opening "
            f"{opening.isoformat(timespec='minutes')}",
        )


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
    ctx = _Ctx(deps, window, now_local, boot, dry_run, record)
    _check_late_wake(ctx)
    opened = rr.open_manifests(deps.root())
    rc = _reconcile(ctx, opened) if opened else _no_manifest(ctx, force)
    if not dry_run:
        if not opened:
            _drill_follow(ctx)
        # tp#3247 B5i: the release queue drains on every real tick, open manifest or not
        try:
            record["reservation_cleanup"] = deps.drain_reservations()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            record["reservation_cleanup"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    return rc, record


def _reconcile(ctx: _Ctx, opened: list[tuple[Path, dict[str, Any]]]) -> int:
    """Open manifests exist: handle each, never park a new generation."""
    record = ctx.record
    record["action"] = "reconcile"
    steps, codes = [], []
    for path, data in opened:
        step, rc = _handle_open(ctx, path, data)
        _readout(ctx, str(step["generation"]), step)
        steps.append(step)
        codes.append(rc)
    record["manifests"] = steps
    if rr.EXIT_NOT_READY in codes:
        return rr.EXIT_NOT_READY
    return 1 if any(codes) else 0


def _no_manifest(ctx: _Ctx, force: bool) -> int:
    """Nothing parked: park only inside the window with the gate open."""
    record = ctx.record
    if not record["in_window"]:
        record.update(action="idle", result="outside the window")
        _evening(ctx)
        return 0
    if not ctx.boot:
        record.update(action="error", result="cannot read the boot id — nothing parked")
        return 1
    gate, detail = _gate(ctx.deps, force, record)
    record["gate"] = detail
    if not gate:
        record.update(action="idle", result="gate closed")
        return 0
    return _park_night(ctx)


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


def _drill_lines(record: dict[str, Any]) -> list[str]:
    lines = []
    for step in [record, *record.get("manifests", [])]:
        for launch, entry in ((step.get("drill_relaunch") or {}).get("relaunch") or {}).items():
            command = f": {entry['command']}" if entry.get("command") else ""
            lines.append(f"  drill launch {launch}: {entry.get('verdict')}{command}")
    return lines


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
    if record.get("iterm"):
        probe = record["iterm"]
        mode = f", park {record['park_mode']}" if record.get("park_mode") else ""
        lines.append(f"  iTerm probe: {probe.get('outcome')} {probe.get('stage') or ''}{mode}")
    if record.get("iterm_warning"):
        lines.append(f"  iTerm warning: {record['iterm_warning']}")
    if isinstance(record.get("result"), dict):
        lines.append(f"  park {record.get('generation')}: {record['result']}")
    for m in record.get("manifests", []):
        lines.append(f"  {m['generation']} [{m.get('phase')}] {m.get('action')}: {m.get('result')}")
        if m.get("not_ready"):
            lines.append(f"    not ready: {m['not_ready']}")
    lines += _drill_lines(record)
    books = [record.get("headless")] + [m.get("headless") for m in record.get("manifests", [])]
    for book in books:
        if not book:
            continue
        lines.append(f"  headless {book.get('generation')}: ready {book.get('headless_ready')}")
        for entry in book.get("entries", []):
            ident = entry.get("launch", entry.get("worker", entry.get("pid")))
            lines.append(
                f"    {entry['kind']} {ident}: {entry.get('request') or '-'} → "
                f"{entry.get('outcome') or 'open'} ({entry.get('detail') or '-'})"
            )
    for failure in record.get("coverage_failures", []):
        lines.append(f"  coverage failure ({failure['kind']}): {failure['detail']}")
    return "\n".join(lines)


def outcome(rc: int, record: dict[str, Any]) -> tuple[str, str]:
    """``(outcome, summary)`` of one real tick for the job wrapper (:mod:`.job_outcome`).

    A non-zero rc is ``error``; a new park is ``acted`` (the window opened); open manifests
    are ``acted`` when a step resumed or parked, else ``noop`` (window already open); the
    idle paths are ``noop`` (outside the window, gate closed). Coverage failures ride along.
    """
    action = str(record.get("action") or "")
    failures = record.get("coverage_failures") or []
    tail = f", {len(failures)} coverage failure(s)" if failures else ""
    if rc:
        result = record.get("result")
        text = result if isinstance(result, str) else f"rc {rc}"
        if action == "reconcile":
            bad = [m for m in record.get("manifests", []) if m.get("rc")]
            text = "; ".join(f"{m.get('generation')} {m.get('action')}" for m in bad) or text
        return "error", f"{action or 'tick'}: {text}{tail}"
    if action == "park":
        counts = (record.get("result") or {}).get("counts")
        parked = f", counts {counts}" if counts else ""
        return "acted", f"update window opened: parked {record.get('generation')}{parked}{tail}"
    if action == "reconcile":
        steps = record.get("manifests", [])
        moved = [m for m in steps if m.get("action") not in (None, "wait")]
        if moved:
            done = ", ".join(f"{m.get('action')} {m.get('generation')}" for m in moved)
            return "acted", f"{done}{tail}"
        return "noop", f"window already open ({len(steps)} parked generation(s)){tail}"
    if record.get("result") == "gate closed":
        return "noop", f"window not due: gate closed ({record.get('gate')}){tail}"
    return "noop", f"window not due ({record.get('window')}, outside){tail}"


def run(args: argparse.Namespace, deps: TickDeps | None = None) -> int:
    """``ccc update-window`` entry point (``-D`` = the read-only terminal diagnose, tp#3247
    B10a): on the Ghostty backend (:func:`terminal.gui_backend`: ``launcher = "ghostty"``, or
    ``"term-open"`` whose probe names Ghostty, tp#3467 B8d) the Ghostty probe
    (:mod:`ghostty_diagnose`, the iTerm fixture flags ``-p`` / ``-P`` refused with exit 2);
    under ``term-open`` with no known terminal exit 1 (:data:`TERM_OPEN_UNKNOWN_REFUSAL`);
    else the iTerm one."""
    diagnose = bool(getattr(args, "diagnose", False))
    plist = bool(getattr(args, "plist", False))
    pane = str(getattr(args, "pane", "") or "")
    if diagnose or plist or pane:
        from . import terminal  # pylint: disable=import-outside-toplevel

        gui = terminal.gui_backend()
        if gui == terminal.BACKEND_TERM_OPEN:
            print(TERM_OPEN_UNKNOWN_REFUSAL, file=sys.stderr)
            return 1
        if gui == terminal.BACKEND_GHOSTTY:
            if plist or pane:
                print(ITERM_FIXTURE_REFUSAL, file=sys.stderr)
                return 2
            from . import ghostty_diagnose  # pylint: disable=import-outside-toplevel

            return ghostty_diagnose.run(args)
    if diagnose or plist:
        from . import iterm_diagnose  # pylint: disable=import-outside-toplevel

        return iterm_diagnose.run(args)
    deps = deps or TickDeps()
    rc, record = tick(deps, force=args.force, dry_run=args.dry_run)
    record["rc"] = rc
    if not args.dry_run:
        job_outcome.report(*outcome(rc, record))
        try:
            append_log(deps.log_path(), record)
        except OSError as exc:
            print(f"warning: cannot write the update-window log: {exc}", file=sys.stderr)
    if args.json:
        print(json.dumps(record, indent=2, ensure_ascii=False, default=str))
    else:
        print(_human(record))
    return rc
