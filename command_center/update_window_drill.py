#!/usr/bin/env python3
"""``ccc update-window-drill`` — the night drill runner for the macOS update park (tp#3247 B12a).

The drill proves, on a real night, that ``ccc update-window`` parks every running session
and every headless run before a restart and brings them back after it. It replaces the
one-shot job of 2026-12-13 (only its log is left) with a verb:

* ``-F/--fixtures`` RECORDS the fixture specs (``fixtures.json`` in the drill's state dir):
  the known idle session UUID (``-i``; default: one live interactive session proven idle
  now), the four fixture kinds and their seats (``-S KIND=LABEL``; default: the default
  account) and the two ``*-test`` tp items the headless fixtures run on (``-W`` the
  dispatch-owned cc-worker worker's item, ``-D`` the dispatcher-leased ``tp drive``
  child's item; both items' repo must end in ``-test``). Nothing is started.
* ``-a/--arm [-t HH:MM]`` writes ``<prefix>.ccc-update-window-drill`` (a calendar job pinned
  to the next in-window occurrence of ``-t``, default the window opening) and loads it
  (``launchctl bootstrap``), bound by ``armed.json`` to the arming boot id, the night's
  date and the window. Refused on battery power (``pmset -g batt``); warns when the lid is
  closed without an external display (``ioreg`` clamshell state). No ``pmset`` change.
* ``-s/--status`` the arming, the specs, the agent and the last run (its fixtures' nonces
  included, for the verdict). ``-u/--disarm`` boots the agent out and removes it.
* ``-r/--run`` is the agent's entry (the firing). It holds ``caffeinate -i -s`` for its
  whole lifetime and takes a durable one-shot claim first: a firing on another boot, date
  or outside the window, or a second firing, does nothing (logged). Then, in order, each a
  **veto** when it fails: auto-install off, the B10a iTerm probe healthy, all-HID idle
  ≥ :data:`IDLE_REQUIRED_SEC`. The fixtures are STAGED now (:class:`Stager`) and each one's
  required state is proven before the park — a scratch interactive session with a
  background task of known length in flight (reached only by typed delivery), a mid-turn
  session whose deterministic turn ends inside the deadline (Stop-hook delivery), the
  cc-worker worker and the ``tp drive`` child, each on its pinned seat; every fixture gets a
  per-run nonce it can recover only through its own handoff or checkpoint. A fixture that
  never reached its state (or an idle session no longer idle) makes the run
  ``inconclusive``: no park, no restart. Then ``ccc update-window -F`` (every running
  session — the fixtures among them — and the headless census), the generation's
  interactive park outcome required, ticks of the open generation until B9b's
  ``headless_ready`` holds (each tick rescans for newly running work), the probe again,
  and immediately before ``sudo -n /sbin/shutdown -r now`` a fresh HID sample that shows no
  input since the first one. A veto after the park or a failed shutdown: same-boot
  reconciliation of that generation (``ccc reboot-resume -m``, which releases the hold
  through the normal path), reported once (one notification).
* ``-P/--preflight`` is a fixture-scoped dry run, any time: it stages its own disposable
  fixture set (the specs of ``-F``, or the same options), takes its own hold, runs a park
  restricted to the interactive fixtures (the park's ``only`` scope) and a headless ledger
  restricted to the two headless fixtures (the manifest's ``headless_only``) under a
  drill-only window override, waits for both executor receipts, reconciles that generation
  on the same boot (the hold's release) and never shuts down. It reports the typed-delivery
  fixture's clean close and both receipts (exit 0 only with all three).

Every step appends one JSON line to ``update-window-drill.log`` in the drill's state dir
(``$CCC_HOME/command-center/update-window-drill/``, ``0600``).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one runner: arming, firing, preflight and its fixtures

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from . import reboot_park as rp
from . import update_window as uw

#: The four fixture kinds, in staging order.
KIND_TYPED = "typed"  # interactive, a background task in flight: typed delivery only
KIND_STOP_HOOK = "stop_hook"  # interactive, mid-turn: the Stop hook delivers the request
KIND_WORKER = "worker"  # a dispatch-owned cc-worker worker (a box launch)
KIND_DRIVE = "drive"  # a dispatcher-leased `tp drive` child (an item-step launch)
KINDS = (KIND_TYPED, KIND_STOP_HOOK, KIND_WORKER, KIND_DRIVE)
INTERACTIVE = (KIND_TYPED, KIND_STOP_HOOK)
HEADLESS = (KIND_WORKER, KIND_DRIVE)

#: All-HID idle the firing requires before it parks.
IDLE_REQUIRED_SEC = 1800.0
#: Slack between two HID samples (rounding, the sampling itself).
HID_SLACK_SEC = 5.0
#: The typed fixture's background task (outlasts the park's start).
BG_TASK_SEC = 3600
#: The mid-turn fixture's deterministic foreground turn (ends inside the 20-min deadline).
TURN_SEC = 300
#: How long the stager waits for every fixture to reach its state, and how often it looks.
PROVE_TIMEOUT_SEC = 420.0
PROVE_POLL_SEC = 15.0
#: How long the firing waits for ``headless_ready`` after the park (ticks every POLL).
HEADLESS_WAIT_SEC = 1800.0
HEADLESS_POLL_SEC = 60.0
#: The preflight's drill-only window: its park deadline plus this slack.
PREFLIGHT_DEADLINE_MIN = 20.0
PREFLIGHT_SLACK = timedelta(minutes=15)
PREFLIGHT_HOLD_REASON = "update-window drill preflight"
SUBPROCESS_TIMEOUT_SEC = 120
TEST_REPO_SUFFIX = "-test"

SHUTDOWN_ARGV = ("sudo", "-n", "/sbin/shutdown", "-r", "now")
CAFFEINATE = "/usr/bin/caffeinate"

FIXTURES_FILE = "fixtures.json"
ARMED_FILE = uw.DRILL_ARMED
LAST_RUN_FILE = "last-run.json"
LOG_FILE = "update-window-drill.log"
OUT_FILE = "update-window-drill.out"
CLAIMS_DIR = "claims"
RUNS_DIR = "runs"
SCRATCH_DIR = "scratch"

#: Interactive park states that end a running entry's park (anything else = not parked).
_PARK_SETTLED = frozenset(
    {
        rp.ST_EXITED,
        rp.ST_PANE_CLOSED,
        rp.ST_TRANSFER_DEFERRED,
        rp.ST_SALVAGE_DEFERRED,
        rp.ST_SALVAGE_PENDING_RESUME,
        rp.ST_IDLE_SKIPPED,
    }
)
_CLEAN_CLOSE = frozenset({rp.ST_EXITED, rp.ST_PANE_CLOSED})
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class DrillError(RuntimeError):
    """A refusal the verb prints and exits 1 on."""


# --------------------------------------------------------------------------- #
# Default side effects
# --------------------------------------------------------------------------- #
def _run(
    argv: list[str], env: dict[str, str] | None = None, timeout: float = SUBPROCESS_TIMEOUT_SEC
) -> tuple[int, str, str]:
    """Run *argv* (no shell) → ``(exit code, stdout, stderr)``; never raises."""
    options: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
    if env:
        options["env"] = {**os.environ, **env}
    try:
        proc = subprocess.run(argv, check=False, **options)  # noqa: S603  # argv, no shell
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:g} s"
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"[:300]
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _default_home() -> Path:
    from . import config  # pylint: disable=import-outside-toplevel

    return config.app_home() / uw.DRILL_DIR


def power_source(pmset_out: str) -> str | None:
    """``pmset -g batt`` → ``"ac"`` / ``"battery"`` (``None``: unreadable)."""
    if "'AC Power'" in pmset_out:
        return "ac"
    if "'Battery Power'" in pmset_out:
        return "battery"
    return None


def _default_power() -> str | None:
    code, out, _ = _run(["/usr/bin/pmset", "-g", "batt"], timeout=30)
    return power_source(out) if code == 0 else None


def clamshell_state(ioreg_out: str) -> dict[str, bool | None]:
    """``ioreg -r -k AppleClamshellState`` → ``closed`` and ``external_display`` (``None``:
    unknown). ``AppleClamshellCausesSleep = No`` while closed means an external display."""

    def flag(key: str) -> bool | None:
        match = re.search(rf'"{key}"\s*=\s*(Yes|No)', ioreg_out)
        return None if match is None else match.group(1) == "Yes"

    closed, causes_sleep = flag("AppleClamshellState"), flag("AppleClamshellCausesSleep")
    return {
        "closed": closed,
        "external_display": None if causes_sleep is None else not causes_sleep,
    }


def _default_clamshell() -> dict[str, bool | None]:
    code, out, _ = _run(
        ["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"], timeout=30
    )
    return clamshell_state(out) if code == 0 else {"closed": None, "external_display": None}


def hid_idle_seconds(ioreg_out: str) -> float | None:
    """``ioreg -c IOHIDSystem`` → the all-HID idle time in seconds (``None``: unreadable)."""
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', ioreg_out)
    return int(match.group(1)) / 1e9 if match else None


def _default_hid_idle() -> float | None:
    code, out, _ = _run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"], timeout=30)
    return hid_idle_seconds(out) if code == 0 else None


def _default_shutdown() -> tuple[int, str]:
    code, out, err = _run(list(SHUTDOWN_ARGV), timeout=60)
    return code, (err or out).strip()[:300]


def _default_caffeinate() -> Callable[[], None]:
    """Start ``caffeinate -i -s -w <our pid>`` (argv, no shell) → its stop callable."""
    try:
        proc = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with
            [CAFFEINATE, "-i", "-s", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return lambda: None

    def stop() -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    return stop


def _default_launchctl(argv: list[str]) -> tuple[int, str]:
    code, out, err = _run(["launchctl", *argv], timeout=60)
    return code, (err or out).strip()[:300]


def _default_label() -> str:
    from . import launchd  # pylint: disable=import-outside-toplevel

    return launchd.update_window_drill_label()


def _default_plist_path() -> Path:
    from . import launchd  # pylint: disable=import-outside-toplevel

    return launchd.update_window_drill_plist_path()


def _default_plist(label: str, log_path: str, when: tuple[int, int, int, int]) -> str:
    from . import launchd  # pylint: disable=import-outside-toplevel

    return launchd.update_window_drill_plist_content(
        launchd._ccc_path(),  # pylint: disable=protected-access
        label,
        log_path,
        when,
    )


def _default_activity(session_id: str) -> str | None:
    """Why the live session counts as running (``""``: proven idle; ``None``: not live)."""
    deps = rp.ParkDeps()
    entries = rp.inventory(deps, deps.bridge(), [session_id])
    entry = next((e for e in entries if e.get("session_id") == session_id), None)
    if entry is None or not entry.get("pid"):
        return None
    return deps.activity(entry)


def _default_live_sessions() -> list[str]:
    return uw._default_live_sessions()  # pylint: disable=protected-access


def _default_seat() -> str:
    from . import accounts  # pylint: disable=import-outside-toplevel

    return accounts.account_label(str(accounts.default_config_dir()))


def _default_tick(force: bool) -> tuple[int, dict[str, Any]]:
    """One ``ccc update-window`` tick (``-F`` with *force*), logged like the agent's."""
    deps = uw.TickDeps()
    rc, record = uw.tick(deps, force=force)
    record["rc"] = rc
    record["via"] = "update-window-drill"
    try:
        uw.append_log(deps.log_path(), record)
    except OSError:
        pass
    return rc, record


def _default_preflight_park(
    only: list[str], generation: str, fields: dict[str, Any], token: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The preflight's scoped park with the tick's headless hooks → ``(summary, readout)``."""
    deps = uw.TickDeps()
    now_local = uw._local(deps, deps.now())  # pylint: disable=protected-access
    window = uw.parse_window(str(fields["window"]))
    ctx = uw._Ctx(deps, window, now_local, deps.boot_id(), False, {})  # pylint: disable=protected-access
    on_open, on_pass = uw._headless_hooks(ctx)  # pylint: disable=protected-access
    summary = rp.park(
        rp.ParkDeps(),
        generation=generation,
        deadline_min=PREFLIGHT_DEADLINE_MIN,
        only=only,
        hold_token=token,
        fields=fields,
        on_open=on_open,
        on_pass=on_pass,
    )
    path = rp.manifest_path(deps.root(), generation)
    uw._final_poll(ctx, path)  # pylint: disable=protected-access
    last = ctx.polls.get(generation)
    return summary, (last or {}).get("readout")


def _default_poll(path: Path) -> dict[str, Any] | None:
    """One headless ledger pass over the manifest *path* → its readout."""
    deps = uw.TickDeps()
    ctx = uw._Ctx(deps, uw.parse_window("00:00-23:59"), uw._local(deps, deps.now()), "", False, {})  # pylint: disable=protected-access
    uw._final_poll(ctx, path)  # pylint: disable=protected-access
    last = ctx.polls.get(str(rp.load_manifest(path).get("generation") or path.stem))
    return (last or {}).get("readout")


@dataclass
class DrillDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc update-window-drill`` (replaced wholesale in tests)."""

    home: Callable[[], Path] = _default_home
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    tz: tzinfo | None = None
    sleep: Callable[[float], None] = lambda s: __import__("time").sleep(s)
    monotonic: Callable[[], float] = lambda: __import__("time").monotonic()
    boot_id: Callable[[], str] = rp.boot_id
    window: Callable[[], str] = uw._default_window  # pylint: disable=protected-access
    auto_install: Callable[[], tuple[bool | None, str]] = uw._default_auto_install  # pylint: disable=protected-access
    power: Callable[[], str | None] = _default_power
    clamshell: Callable[[], dict[str, bool | None]] = _default_clamshell
    hid_idle: Callable[[], float | None] = _default_hid_idle
    probe: Callable[[], dict[str, Any]] = uw._default_probe  # pylint: disable=protected-access
    stager: Stager | None = None  # None = Stager(StageDeps(activity=...))
    tick: Callable[[bool], tuple[int, dict[str, Any]]] = _default_tick
    preflight_park: Callable[
        [list[str], str, dict[str, Any], str], tuple[dict[str, Any], dict[str, Any] | None]
    ] = _default_preflight_park
    poll: Callable[[Path], dict[str, Any] | None] = _default_poll
    hold: Callable[[datetime, str], tuple[str | None, str]] = uw._default_hold  # pylint: disable=protected-access
    release: Callable[[str], str] = uw.rr._default_release  # pylint: disable=protected-access
    resume: Callable[[Path], tuple[int, dict[str, Any] | str]] = uw._default_resume  # pylint: disable=protected-access
    root: Callable[[], Path] = rp._default_root  # pylint: disable=protected-access
    shutdown: Callable[[], tuple[int, str]] = _default_shutdown
    caffeinate: Callable[[], Callable[[], None]] = _default_caffeinate
    launchctl: Callable[[list[str]], tuple[int, str]] = _default_launchctl
    label: Callable[[], str] = _default_label
    plist_path: Callable[[], Path] = _default_plist_path
    plist: Callable[[str, str, tuple[int, int, int, int]], str] = _default_plist
    notify: Callable[[str], None] = uw._default_notify  # pylint: disable=protected-access
    live_sessions: Callable[[], list[str]] = _default_live_sessions
    activity: Callable[[str], str | None] = _default_activity
    default_seat: Callable[[], str] = _default_seat
    uid: Callable[[], int] = os.getuid
    extra: dict[str, Any] = field(default_factory=dict)

    def the_stager(self) -> Stager:
        if self.stager is None:
            self.stager = Stager(StageDeps(activity=self.activity))
        return self.stager


# --------------------------------------------------------------------------- #
# Small file helpers
# --------------------------------------------------------------------------- #
def _write_json(path: Path, data: Any) -> None:
    """Atomic, durable ``0600`` JSON (the park's manifest writer)."""
    rp.write_manifest(path, json.loads(json.dumps(data, default=str)))


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _take_claim(path: Path, data: dict[str, Any]) -> bool:
    """Create *path* exclusively (``0600``, fsynced) → ``False`` when it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, rp.FILE_MODE)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, default=str)
        stream.flush()
        os.fsync(stream.fileno())
    return True


def _local(deps: DrillDeps, when: datetime) -> datetime:
    return when.astimezone(deps.tz) if deps.tz is not None else when.astimezone()


def _stamp(deps: DrillDeps) -> str:
    return _local(deps, deps.now()).isoformat(timespec="seconds")


class _Log:
    """The drill's JSON-lines log; every line also kept for the run's report."""

    def __init__(self, deps: DrillDeps, run_id: str) -> None:
        self.deps = deps
        self.run_id = run_id
        self.lines: list[dict[str, Any]] = []

    def __call__(self, step: str, **fields: Any) -> dict[str, Any]:
        line = {"at": _stamp(self.deps), "run": self.run_id, "step": step, **fields}
        self.lines.append(line)
        try:
            uw.append_log(self.deps.home() / LOG_FILE, line)
        except OSError:
            pass
        return line


# --------------------------------------------------------------------------- #
# Fixture specs (-F)
# --------------------------------------------------------------------------- #
def _seats(raw: list[str] | None, default: str) -> dict[str, str]:
    seats = dict.fromkeys(KINDS, default)
    for item in raw or ():
        kind, sep, label = item.partition("=")
        if not sep or kind not in KINDS or not label.strip():
            raise DrillError(f"-S {item!r}: expected KIND=LABEL, KIND one of {', '.join(KINDS)}")
        seats[kind] = label.strip()
    return seats


def _pick_idle(deps: DrillDeps) -> str:
    """One live interactive session proven idle now (sorted: the first)."""
    for sid in sorted(deps.live_sessions()):
        if deps.activity(sid) == "":
            return sid
    raise DrillError("no live interactive session is proven idle now: pass -i UUID")


def build_specs(deps: DrillDeps, args: argparse.Namespace) -> dict[str, Any]:
    """The fixture specs from the options, filled from the recorded ones (``-F`` / ``-P``)."""
    old = _read_json(deps.home() / FIXTURES_FILE) or {}
    old_items = {f["kind"]: f.get("item") for f in old.get("fixtures", []) if isinstance(f, dict)}
    old_seats = {f["kind"]: f.get("seat") for f in old.get("fixtures", []) if isinstance(f, dict)}
    seats = _seats(getattr(args, "seat", None), deps.default_seat())
    for kind, label in old_seats.items():
        if label and not any(s.startswith(f"{kind}=") for s in getattr(args, "seat", None) or ()):
            seats[kind] = str(label)
    idle = getattr(args, "idle", None) or old.get("idle_session") or _pick_idle(deps)
    if not _UUID_RE.match(str(idle)):
        raise DrillError(f"-i {idle!r} is not a session UUID")
    items = {
        KIND_WORKER: getattr(args, "worker_item", None) or old_items.get(KIND_WORKER),
        KIND_DRIVE: getattr(args, "drive_item", None) or old_items.get(KIND_DRIVE),
    }
    missing = [f"-{'W' if k == KIND_WORKER else 'D'}" for k, v in items.items() if not v]
    if missing:
        raise DrillError(
            f"no *-test tp item for the headless fixtures: pass {' and '.join(missing)} N"
        )
    stager = deps.the_stager()
    for kind, item in items.items():
        repo = stager.item_repo(int(str(item)))
        if not repo or not repo.rstrip("/").endswith(TEST_REPO_SUFFIX):
            raise DrillError(
                f"tp#{item} ({kind} fixture) is not a *{TEST_REPO_SUFFIX} item (repo {repo!r})"
            )
    fixtures: list[dict[str, Any]] = []
    for kind in KINDS:
        spec: dict[str, Any] = {"kind": kind, "seat": seats[kind]}
        if kind in items:
            spec["item"] = int(str(items[kind]))
        if kind == KIND_TYPED:
            spec["background_sec"] = BG_TASK_SEC
        if kind == KIND_STOP_HOOK:
            spec["turn_sec"] = TURN_SEC
        fixtures.append(spec)
    return {
        "recorded_at": _stamp(deps),
        "idle_session": str(idle),
        "fixtures": fixtures,
        "scratch": str(deps.home() / SCRATCH_DIR),
    }


# --------------------------------------------------------------------------- #
# The fixture stager
# --------------------------------------------------------------------------- #
@dataclass
class StageDeps:
    """The stager's side effects: argv runs (``ccc``, ``tp``, ``cc-worker.py``) and the
    session activity read."""

    run: Callable[..., tuple[int, str, str]] = _run
    which: Callable[[str], str | None] = shutil.which
    activity: Callable[[str], str | None] = _default_activity


def _json_doc(out: str) -> Any:
    try:
        return json.loads(out)
    except ValueError:
        lines = [ln for ln in out.strip().splitlines() if ln.strip().startswith("{")]
        try:
            return json.loads(lines[-1]) if lines else None
        except ValueError:
            return None


def _launch_id(doc: Any) -> int | None:
    """The launch id of a ``tp launch add|plan -j`` reply."""
    if isinstance(doc, dict):
        for key in ("launch_id", "id"):
            if isinstance(doc.get(key), int):
                return int(doc[key])
        inner = doc.get("launch")
        if isinstance(inner, dict) and isinstance(inner.get("id"), int):
            return int(inner["id"])
    return None


def _prompt(kind: str, run_id: str, nonce: str) -> str:
    keep = (
        f"Your drill nonce is {nonce}. Keep it only in this conversation: never write it to a "
        "file, a commit or a message. If you are asked to write a handoff, include the line "
        f"`drill nonce: <the nonce>` in it. If you start from a handoff of this drill, your "
        "first reply begins with `DRILL-NONCE <the nonce from the handoff>`."
    )
    if kind == KIND_TYPED:
        work = (
            f"Start `sleep {BG_TASK_SEC}` with the Bash tool's run_in_background option, then "
            "reply `fixture ready` and end your turn. Do nothing else until a message arrives."
        )
    else:
        work = (
            f"Run `sleep {TURN_SEC}` in the FOREGROUND with the Bash tool (timeout 600000 ms), "
            "then reply `turn done` and end your turn. Do nothing else."
        )
    return f"ccc update-window drill fixture ({kind}), run {run_id}. {keep}\n\n{work}\n"


def _headless_note(nonce: str) -> str:
    return (
        f"ccc update-window drill: your drill nonce is {nonce}. Keep it only in this run. If "
        f"you write a reboot checkpoint, include `drill nonce: {nonce}` in it; a run that "
        "resumes from that checkpoint starts its report with `DRILL-NONCE <the nonce>`."
    )


class Stager:
    """Stage the fixtures at fire time and prove each one's required state."""

    def __init__(self, deps: StageDeps) -> None:
        self.deps = deps

    def _exe(self, name: str) -> str:
        exe = self.deps.which(name)
        if not exe:
            raise DrillError(f"{name} not found")
        return exe

    def item_repo(self, item: int) -> str | None:
        """The tp item's repo (``tp show N -j``), ``None`` when unreadable."""
        code, out, _ = self.deps.run([self._exe("tp"), "show", str(item), "-j"])
        doc = _json_doc(out) if code == 0 else None
        if isinstance(doc, dict):
            inner: dict[str, Any] = doc["item"] if isinstance(doc.get("item"), dict) else doc
            return str(inner.get("repo") or "") or None
        return None

    def stage(self, spec: dict[str, Any], run_id: str, nonce: str, scratch: Path) -> dict[str, Any]:
        """Start one fixture → its handle (ids, seat, nonce; ``error`` when it failed)."""
        handle: dict[str, Any] = {"kind": spec["kind"], "seat": spec["seat"], "nonce": nonce}
        try:
            if spec["kind"] in INTERACTIVE:
                handle.update(self._interactive(spec, run_id, nonce, scratch))
            else:
                handle.update(self._headless(spec, nonce))
        except DrillError as exc:
            handle["error"] = str(exc)
        return handle

    def _interactive(
        self, spec: dict[str, Any], run_id: str, nonce: str, scratch: Path
    ) -> dict[str, Any]:
        ccc = self._exe("ccc")
        scratch.mkdir(parents=True, exist_ok=True)
        prompt = scratch / f"{run_id}-{spec['kind']}.prompt"
        fd = os.open(str(prompt), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, rp.FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_prompt(spec["kind"], run_id, nonce))
        argv = [
            ccc, "new-job",
            "-a", f"update-window drill fixture {spec['kind']} ({run_id})",
            "-P", str(prompt),
            "-c", str(scratch),
            "-A", str(spec["seat"]),
            "-K", f"uw-drill-{run_id}-{spec['kind']}",
            "-l", "-J",
        ]  # fmt: skip
        code, out, err = self.deps.run(argv)
        doc = _json_doc(out) if code == 0 else None
        sid = str(doc.get("session_id") or "") if isinstance(doc, dict) else ""
        if not sid:
            raise DrillError(f"ccc new-job failed: {(err or out).strip()[:200]}")
        code, out, err = self.deps.run([ccc, "open-job", sid, "-j"])
        if code != 0:
            raise DrillError(f"ccc open-job {sid} failed: {(err or out).strip()[:200]}")
        doc = _json_doc(out)
        launcher = doc.get("launcher") if isinstance(doc, dict) else None
        return {"session_id": sid, "launcher": launcher}

    def _headless(self, spec: dict[str, Any], nonce: str) -> dict[str, Any]:
        tp = self._exe("tp")
        item = str(spec["item"])
        if spec["kind"] == KIND_WORKER:
            argv = [tp, "launch", "plan", item, "-j"]  # the next unlanded box: a box launch
        else:
            argv = [tp, "launch", "add", item, "-k", "work", "-m", "sonnet", "-j"]
        code, out, err = self.deps.run(argv)
        launch = _launch_id(_json_doc(out)) if code == 0 else None
        if launch is None:
            raise DrillError(f"{' '.join(argv[1:3])} {item} failed: {(err or out).strip()[:200]}")
        code, out, err = self.deps.run(
            [tp, "launch", "say", str(launch), "-t", _headless_note(nonce)]
        )
        if code != 0:
            raise DrillError(f"tp launch say {launch} failed: {(err or out).strip()[:200]}")
        # One in-process sweep with the fixture's seat pinned (tp's TP_CLAUDE_ACCOUNT pin).
        code, out, err = self.deps.run(
            [tp, "dispatch", "-o", "-i", "-m", "on", "-c", "1"],
            env={"TP_CLAUDE_ACCOUNT": str(spec["seat"])},
        )
        return {"launch": launch, "item": spec["item"], "sweep_rc": code}

    # ------------------------------------------------------------------ proof
    def prove(self, handle: dict[str, Any]) -> tuple[bool, str]:
        """Is the fixture in its required state now? → ``(ok, detail)``."""
        if handle.get("error"):
            return False, f"not staged: {handle['error']}"
        if handle["kind"] in INTERACTIVE:
            return self._prove_interactive(handle)
        return self._prove_headless(handle)

    def _prove_interactive(self, handle: dict[str, Any]) -> tuple[bool, str]:
        why = self.deps.activity(str(handle["session_id"]))
        if why is None:
            return False, "session not live"
        if handle["kind"] == KIND_TYPED:
            ok = "background" in why.lower() and not why.startswith("mid-turn")
            return ok, why or "idle (no background task in flight)"
        ok = why.startswith("mid-turn (busy")
        return ok, why or "idle (its turn already ended)"

    def _launch_show(self, tp: str, launch: int) -> dict[str, Any]:
        code, out, _ = self.deps.run([tp, "launch", "show", str(launch), "-j"])
        doc = _json_doc(out) if code == 0 else None
        inner = doc.get("launch") if isinstance(doc, dict) else None
        return inner if isinstance(inner, dict) else {}

    def _prove_headless(self, handle: dict[str, Any]) -> tuple[bool, str]:  # pylint: disable=too-many-return-statements  # one exit per refusal
        tp = self._exe("tp")
        row = self._launch_show(tp, int(handle["launch"]))
        state, seat = str(row.get("state") or ""), str(row.get("account") or "")
        handle["attempt"] = row.get("attempt_id")
        if state != "running":
            return False, f"launch {handle['launch']} {state or 'unreadable'}"
        if seat.removeprefix("claude:") != str(handle["seat"]).removeprefix("claude:"):
            return False, f"launch {handle['launch']} leased on seat {seat!r}, not the pinned one"
        if handle["kind"] == KIND_DRIVE:
            if str(row.get("kind")) == "box":
                return False, f"launch {handle['launch']} is a box launch, not a drive step"
            return True, f"drive child running on {seat} (attempt {row.get('attempt_id')})"
        code, out, _ = self.deps.run([self._exe("cc-worker.py"), "list", "-n", "-j"])
        doc = _json_doc(out) if code == 0 else None
        rows = (
            doc
            if isinstance(doc, list)
            else (doc or {}).get("workers")
            if isinstance(doc, dict)
            else None
        )
        for worker in rows or ():
            if (
                isinstance(worker, dict)
                and worker.get("item") == handle["item"]
                and worker.get("overseer_kind") == "dispatch"
                and worker.get("lease")
                and worker.get("reboot_candidate") == "live"
            ):
                handle["worker"] = worker.get("name")
                if str(worker.get("account")) != str(handle["seat"]).removeprefix("claude:"):
                    return False, f"worker {worker.get('name')} on seat {worker.get('account')!r}"
                return True, f"worker {worker.get('name')} live on {worker.get('account')}"
        return False, f"no live dispatch-owned worker for tp#{handle['item']} yet"


def _stage_all(
    deps: DrillDeps, specs: dict[str, Any], run_id: str, log: _Log
) -> tuple[list[dict[str, Any]], list[str]]:
    """Stage every fixture, then prove each one's state within :data:`PROVE_TIMEOUT_SEC`
    → ``(handles, unproven details)``."""
    stager = deps.the_stager()
    scratch = Path(str(specs.get("scratch") or deps.home() / SCRATCH_DIR))
    handles = [
        stager.stage(spec, run_id, secrets.token_hex(8), scratch) for spec in specs["fixtures"]
    ]
    log("fixtures_staged", fixtures=[_public(h) for h in handles])
    until = deps.monotonic() + PROVE_TIMEOUT_SEC
    while True:
        open_ = []
        for handle in handles:
            if handle.get("proven"):
                continue
            ok, detail = stager.prove(handle)
            handle["state"] = detail
            if ok:
                handle["proven"] = deps.now().isoformat(timespec="seconds")
            else:
                open_.append(f"{handle['kind']}: {detail}")
        if not open_ or deps.monotonic() >= until or any(h.get("error") for h in handles):
            break
        deps.sleep(PROVE_POLL_SEC)
    log("fixtures_proven", ok=not open_, unproven=open_, fixtures=[_public(h) for h in handles])
    return handles, open_


def _public(handle: dict[str, Any]) -> dict[str, Any]:
    """A fixture handle without its nonce (the log; the run file keeps the nonce)."""
    return {k: v for k, v in handle.items() if k != "nonce"}


# --------------------------------------------------------------------------- #
# Arming (-a, -s, -u)
# --------------------------------------------------------------------------- #
def _parse_time(text: str) -> tuple[int, int]:
    match = _TIME_RE.match(text or "")
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise DrillError(f"-t {text!r} is not HH:MM")
    return int(match.group(1)), int(match.group(2))


def next_occurrence(window: uw.Window, hhmm: tuple[int, int], now_local: datetime) -> datetime:
    """The first local instant at *hhmm* strictly after *now_local* (refused outside the
    window)."""
    at = now_local.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    if at <= now_local:
        at += timedelta(days=1)
    if not window.contains(at):
        raise DrillError(f"-t {hhmm[0]:02d}:{hhmm[1]:02d} is outside the window {window}")
    return at


def arm(deps: DrillDeps, at_text: str | None) -> dict[str, Any]:
    """``-a``: write and load the one-shot agent, bound to this boot, date and window."""
    if _read_json(deps.home() / FIXTURES_FILE) is None:
        raise DrillError("no fixture specs recorded: run `ccc update-window-drill -F` first")
    power = deps.power()
    if power != "ac":
        raise DrillError(
            f"refusing to arm on {power or 'an unknown'} power: connect AC power and re-run -a"
        )
    out: dict[str, Any] = {"power": power, "warnings": []}
    lid = deps.clamshell()
    out["clamshell"] = lid
    if lid.get("closed") and not lid.get("external_display"):
        out["warnings"].append(
            "the lid is closed without an external display: maintenance sleep would stall "
            "the park — open the lid (or attach a display) for the drill night"
        )
    window = uw.parse_window(deps.window())
    hhmm = _parse_time(at_text) if at_text else (window.start.hour, window.start.minute)
    boot = deps.boot_id()
    if not boot:
        raise DrillError("cannot read the boot id — not armed")
    when = next_occurrence(window, hhmm, _local(deps, deps.now()))
    label = deps.label()
    record = {
        "arm_id": f"{when:%Y%m%dT%H%M}-{secrets.token_hex(3)}",
        "armed_at": _stamp(deps),
        "boot_id": boot,
        "date": when.date().isoformat(),
        "at": when.isoformat(timespec="minutes"),
        "window": str(window),
        "label": label,
        "disarmed_at": None,
    }
    path = deps.plist_path()
    content = deps.plist(
        label, str(deps.home() / OUT_FILE), (when.month, when.day, when.hour, when.minute)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{deps.uid()}"
    deps.launchctl(["bootout", f"{domain}/{label}"])  # a previous arming: replaced
    _write_json(deps.home() / ARMED_FILE, record)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    code, detail = deps.launchctl(["bootstrap", domain, str(path)])
    out.update(armed=record, plist=str(path), bootstrap="ok" if code == 0 else detail)
    if code != 0:
        raise DrillError(f"launchctl bootstrap failed: {detail} (plist written: {path})")
    return out


def disarm(deps: DrillDeps) -> dict[str, Any]:
    """``-u``: boot the agent out, remove its plist, mark the arming disarmed."""
    label = deps.label()
    code, detail = deps.launchctl(["bootout", f"gui/{deps.uid()}/{label}"])
    path = deps.plist_path()
    existed = path.exists()
    path.unlink(missing_ok=True)
    armed = _read_json(deps.home() / ARMED_FILE)
    if armed and not armed.get("disarmed_at"):
        armed["disarmed_at"] = _stamp(deps)
        _write_json(deps.home() / ARMED_FILE, armed)
    return {
        "label": label,
        "bootout": "ok" if code == 0 else f"not loaded ({detail})",
        "plist_removed": existed,
        "armed": armed,
    }


def status(deps: DrillDeps) -> dict[str, Any]:
    """``-s``: arming, specs, the agent and the last run."""
    label = deps.label()
    code, _ = deps.launchctl(["print", f"gui/{deps.uid()}/{label}"])
    home = deps.home()
    return {
        "armed": _read_json(home / ARMED_FILE),
        "armed_now": armed_now(deps),
        "fixtures": _read_json(home / FIXTURES_FILE),
        "agent": {"label": label, "plist": deps.plist_path().exists(), "loaded": code == 0},
        "last_run": _read_json(home / LAST_RUN_FILE),
        "log": str(home / LOG_FILE),
    }


def armed_now(deps: DrillDeps | None = None) -> bool:
    """An arming not disarmed whose night is today or later (the evening warning's gate)."""
    deps = deps or DrillDeps()
    return uw.drill_armed(deps.home() / ARMED_FILE, _local(deps, deps.now()).date().isoformat())


# --------------------------------------------------------------------------- #
# The firing (-r)
# --------------------------------------------------------------------------- #
@dataclass
class _Fire:
    """One firing's state: its log, verdict and the generation it parked."""

    deps: DrillDeps
    log: _Log
    report: dict[str, Any]
    generation: str | None = None
    hid0: tuple[float, float] | None = None  # (idle seconds, monotonic) of the first sample

    def finish(self, verdict: str, rc: int, **fields: Any) -> int:
        self.report.update(verdict=verdict, rc=rc, finished_at=_stamp(self.deps), **fields)
        self.log("verdict", verdict=verdict, rc=rc, **fields)
        _write_json(self.deps.home() / LAST_RUN_FILE, self.report)
        return rc


def _binding(deps: DrillDeps, armed: dict[str, Any] | None) -> str:  # pylint: disable=too-many-return-statements  # one exit per refusal
    """Why this firing is not the armed one (``""``: it is)."""
    if not armed:
        return "not armed"
    if armed.get("disarmed_at"):
        return "disarmed"
    if armed.get("boot_id") != deps.boot_id():
        return "another boot than the arming one"
    now_local = _local(deps, deps.now())
    try:
        window = uw.parse_window(str(armed.get("window") or ""))
    except ValueError:
        return "the arming records no valid window"
    if not window.contains(now_local):
        return f"outside the armed window {window}"
    if str(armed.get("date")) != now_local.date().isoformat():
        return f"not the armed night {armed.get('date')}"
    return ""


def _hid_sample(job: _Fire) -> float | None:
    try:
        return job.deps.hid_idle()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def _input_since_first(job: _Fire) -> str:
    """Why HID input occurred since the first sample (``""``: none)."""
    if job.hid0 is None:
        return "no first HID sample"
    idle = _hid_sample(job)
    elapsed = job.deps.monotonic() - job.hid0[1]
    job.log("idle_recheck", hid_idle_sec=idle, since_first_sec=round(elapsed, 1))
    if idle is None:
        return "HID idle time unreadable"
    if idle + HID_SLACK_SEC < job.hid0[0] + elapsed:
        return f"HID input {idle:.0f} s ago, after the first sample"
    return ""


def _probe(job: _Fire, step: str) -> str:
    """The B10a probe → why it vetoes (``""``: healthy)."""
    try:
        probe = dict(job.deps.probe())
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        probe = {"outcome": "probe_failed", "error": f"{type(exc).__name__}: {exc}"[:200]}
    unresponsive = str(probe.get("outcome")) not in uw.PROBE_FINE
    job.log(step, iterm=probe, unresponsive=unresponsive)
    return f"iTerm probe {probe.get('outcome')}" if unresponsive else ""


def _pre_checks(job: _Fire) -> str:
    """Auto-install off, the probe healthy, all-HID idle → the first veto (``""``: none)."""
    deps = job.deps
    on, detail = deps.auto_install()
    job.log("auto_install", on=on, detail=detail)
    if on is not False:
        return f"auto-install not off ({detail})"
    why = _probe(job, "probe")
    if why:
        return why
    idle = _hid_sample(job)
    job.log("idle_check", hid_idle_sec=idle, required_sec=IDLE_REQUIRED_SEC)
    if idle is None:
        return "HID idle time unreadable"
    if idle < IDLE_REQUIRED_SEC:
        return f"HID idle {idle:.0f} s < {IDLE_REQUIRED_SEC:.0f} s"
    job.hid0 = (idle, deps.monotonic())
    return ""


def park_outcome(data: dict[str, Any]) -> str:
    """Why the generation's interactive park did not finish (``""``: it did)."""
    if data.get("phase") != "parked":
        return f"park phase {data.get('phase')!r}, not parked"
    stuck = [
        f"{e.get('session_id')} {e.get('state')}"
        for e in data.get("entries", [])
        if e.get("state") not in _PARK_SETTLED
    ]
    return f"entries not parked: {', '.join(stuck)}" if stuck else ""


def _manifest(deps: DrillDeps, gen: str) -> tuple[Path, dict[str, Any] | None]:
    path = rp.manifest_path(deps.root(), gen)
    try:
        return path, rp.load_manifest(path)
    except (OSError, ValueError, RuntimeError):
        return path, None


def _wait_headless(job: _Fire, gen: str) -> str:
    """Ticks of the open generation (each rescans and polls) until ``headless_ready`` →
    why not (``""``: ready, nothing newly running)."""
    deps = job.deps
    until = deps.monotonic() + HEADLESS_WAIT_SEC
    while True:
        rc, record = deps.tick(False)
        step = next((m for m in record.get("manifests", []) if m.get("generation") == gen), None)
        late = [f for f in record.get("coverage_failures", []) if f.get("kind") == "late_session"]
        ready = bool(step and step.get("headless_ready"))
        rescanned = bool(step and step.get("action") == "rescan_park")
        job.log(
            "headless_wait",
            rc=rc,
            action=(step or {}).get("action"),
            headless_ready=ready,
            headless=(step or {}).get("headless"),
            late_sessions=(step or {}).get("late_sessions"),
            coverage_failures=record.get("coverage_failures"),
        )
        if late:
            return f"session discovered after the deadline: {late[0].get('detail')}"
        if step is None:
            return f"generation {gen} not open any more ({record.get('action')})"
        if ready and not rescanned:
            return ""
        if deps.monotonic() >= until:
            return "headless_ready false after the wait"
        deps.sleep(HEADLESS_POLL_SEC)


def _reconcile(job: _Fire, why: str) -> None:
    """Same-boot reconciliation of the parked generation (releases its hold), reported
    once."""
    deps = job.deps
    if job.generation:
        path = rp.manifest_path(deps.root(), job.generation)
        rc, out = deps.resume(path)
        result: Any = out
        if isinstance(out, dict):
            result = [
                {k: m.get(k) for k in ("generation", "mode", "phase", "counts", "hold_release")}
                for m in out.get("manifests", [])
            ]
        job.log("reconcile", generation=job.generation, rc=rc, result=result)
        job.report["reconcile"] = {"rc": rc, "result": result}
    try:
        deps.notify(f"ccc update-window drill: no restart — {why}")
        job.report["notice"] = "sent"
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        job.report["notice"] = f"send failed: {type(exc).__name__}"


def _veto(job: _Fire, why: str) -> int:
    _reconcile(job, why)
    return job.finish("vetoed", 1, why=why)


def fire(deps: DrillDeps) -> int:
    """``-r``: the armed firing (see the module doc)."""
    stop = deps.caffeinate()
    try:
        return _fire(deps)
    finally:
        stop()


def _fire(deps: DrillDeps) -> int:  # pylint: disable=too-many-return-statements
    home = deps.home()
    armed = _read_json(home / ARMED_FILE)
    run_id = f"{_local(deps, deps.now()):%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
    log = _Log(deps, run_id)
    log("start", pid=os.getpid(), boot_id=deps.boot_id(), arm_id=(armed or {}).get("arm_id"))
    why = _binding(deps, armed)
    if why:
        log("skipped", why=why)  # no claim taken: the armed firing still can run
        return 0
    assert armed is not None  # noqa: S101  # _binding refused a missing arming
    claim = home / CLAIMS_DIR / f"{armed['arm_id']}.json"
    if not _take_claim(claim, {"run": run_id, "at": _stamp(deps), "pid": os.getpid()}):
        log("skipped", why="duplicate firing: the one-shot claim is taken")
        return 0
    report: dict[str, Any] = {"run": run_id, "arm_id": armed["arm_id"], "started_at": _stamp(deps)}
    job = _Fire(deps, log, report)
    specs = _read_json(home / FIXTURES_FILE)
    if not specs:
        return job.finish("inconclusive", 2, why="no fixture specs recorded")
    why = _pre_checks(job)
    if why:
        return _veto(job, why)
    idle_state = deps.activity(str(specs.get("idle_session")))
    log("idle_session", session_id=specs.get("idle_session"), activity=idle_state)
    handles, unproven = _stage_all(deps, specs, run_id, log)
    report["fixtures"] = handles
    _write_json(home / RUNS_DIR / f"{run_id}.json", report)
    if idle_state != "":
        unproven.append(f"idle session {specs.get('idle_session')}: {idle_state or 'not live'}")
    if unproven:
        _reconcile(job, "inconclusive: " + "; ".join(unproven))
        return job.finish("inconclusive", 2, unproven=unproven)
    rc, record = deps.tick(True)
    job.generation = record.get("generation") if record.get("action") == "park" else None
    log(
        "park",
        rc=rc,
        action=record.get("action"),
        generation=job.generation,
        hold=record.get("hold"),
        park_mode=record.get("park_mode"),
        result=record.get("result"),
        headless_ready=record.get("headless_ready"),
        coverage_failures=record.get("coverage_failures"),
    )
    report["generation"] = job.generation
    if rc != 0 or not job.generation:
        return _veto(job, f"update-window -F did not park ({record.get('action')}, rc {rc})")
    _, data = _manifest(deps, job.generation)
    why = park_outcome(data) if data is not None else "manifest unreadable"
    log("manifest", generation=job.generation, outcome=why or "parked", counts=record.get("result"))
    if why:
        return _veto(job, why)
    why = _wait_headless(job, job.generation)
    if why:
        return _veto(job, why)
    why = _probe(job, "probe_again") or _input_since_first(job)
    if why:
        return _veto(job, why)
    log("restart", command=" ".join(SHUTDOWN_ARGV), generation=job.generation)
    report["restart_at"] = _stamp(deps)
    _write_json(home / LAST_RUN_FILE, {**report, "verdict": "restarting"})
    code, detail = deps.shutdown()
    if code != 0:
        why = f"shutdown failed (exit {code}): {detail}"
        _reconcile(job, why)
        return job.finish("shutdown_failed", 1, why=why)
    return job.finish("restarting", 0)


# --------------------------------------------------------------------------- #
# The preflight (-P)
# --------------------------------------------------------------------------- #
def preflight(deps: DrillDeps, specs: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """``-P``: the fixture-scoped dry run (own fixtures, own hold, ``only`` park, no
    shutdown) → ``(exit status, report)``."""
    now_local = _local(deps, deps.now())
    run_id = f"pre-{now_local:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
    log = _Log(deps, run_id)
    report: dict[str, Any] = {"run": run_id, "preflight": True, "started_at": _stamp(deps)}
    log("preflight_start", boot_id=deps.boot_id())
    handles, unproven = _stage_all(deps, specs, run_id, log)
    report["fixtures"] = handles
    _write_json(deps.home() / RUNS_DIR / f"{run_id}.json", report)
    if unproven:
        report.update(verdict="inconclusive", unproven=unproven)
        return 2, report
    by_kind = {h["kind"]: h for h in handles}
    only = [str(by_kind[k]["session_id"]) for k in INTERACTIVE]
    end = now_local + timedelta(minutes=PREFLIGHT_DEADLINE_MIN) + PREFLIGHT_SLACK
    override = f"{now_local:%H:%M}-{end:%H:%M}"
    until = end + uw.HOLD_GRACE
    token, detail = deps.hold(until, PREFLIGHT_HOLD_REASON)
    log("preflight_hold", hold=detail, until=until.isoformat(timespec="seconds"))
    if not token:
        report.update(verdict="hold_refused", hold=detail)
        return 1, report
    gen = rp.new_generation(deps.now())
    fields = {
        "window": override,
        "window_end": end.isoformat(timespec="seconds"),
        "hold_until": until.isoformat(timespec="seconds"),
        "drill": {"preflight": True, "run": run_id},
        "headless_only": {
            "launches": [int(by_kind[KIND_DRIVE]["launch"])],
            "workers": [str(by_kind[KIND_WORKER].get("worker") or "")],
        },
    }
    report.update(generation=gen, window_override=override)
    try:
        summary, readout = deps.preflight_park(only, gen, fields, token)
    except (RuntimeError, ValueError, OSError) as exc:
        log("preflight_park", error=str(exc)[:300])
        path = rp.manifest_path(deps.root(), gen)
        if not path.exists():
            report["hold_release"] = deps.release(token)
        else:
            report["reconcile"] = deps.resume(path)[0]
        report.update(verdict="park_failed", why=str(exc)[:300])
        return 1, report
    log("preflight_park", result={"phase": summary.get("phase"), "counts": summary.get("counts")})
    path = rp.manifest_path(deps.root(), gen)
    deadline = deps.monotonic() + HEADLESS_WAIT_SEC
    while not (readout or {}).get("headless_ready") and deps.monotonic() < deadline:
        deps.sleep(HEADLESS_POLL_SEC)
        readout = deps.poll(path)
    _, data = _manifest(deps, gen)
    report.update(_preflight_receipts(data or {}, gen, by_kind, readout or {}, deps.root()))
    rc, out = deps.resume(path)  # same boot: reconciles the generation, releases the hold
    report["reconcile"] = {
        "rc": rc,
        "hold_release": [m.get("hold_release") for m in out.get("manifests", [])]
        if isinstance(out, dict)
        else out,
    }
    if rc != 0:
        report["hold_release"] = deps.release(token)
    ok = report["typed_clean_close"]["ok"] and all(r["ok"] for r in report["receipts"])
    report["verdict"] = "pass" if ok else "fail"
    log("preflight_verdict", verdict=report["verdict"], reconcile=report["reconcile"])
    return (0 if ok else 1), report


def _preflight_receipts(
    data: dict[str, Any],
    gen: str,
    by_kind: dict[str, dict[str, Any]],
    readout: dict[str, Any],
    root: Path,
) -> dict[str, Any]:
    typed_sid = str(by_kind[KIND_TYPED]["session_id"])
    entry: dict[str, Any] = next(
        (e for e in data.get("entries", []) if e.get("session_id") == typed_sid), {}
    )
    owner = rp.claim_owner(root, gen, typed_sid)
    clean = entry.get("state") in _CLEAN_CLOSE and owner == rp.OWNER_PARK
    receipts = []
    for kind in HEADLESS:
        handle = by_kind[kind]
        match: dict[str, Any] = next(
            (
                e
                for e in readout.get("entries", [])
                if (kind == KIND_DRIVE and e.get("launch") == handle.get("launch"))
                or (kind == KIND_WORKER and e.get("worker") == handle.get("worker"))
            ),
            {},
        )
        receipts.append(
            {
                "kind": kind,
                "id": handle.get("launch") if kind == KIND_DRIVE else handle.get("worker"),
                "request": match.get("request"),
                "outcome": match.get("outcome"),
                "ok": match.get("outcome") == "checkpointed_exited",
            }
        )
    return {
        "typed_clean_close": {
            "session_id": typed_sid,
            "state": entry.get("state"),
            "claim": owner or None,
            "ok": clean,
        },
        "receipts": receipts,
        "headless_ready": bool(readout.get("headless_ready")),
        "scope": {"only": data.get("only"), "headless_only": data.get("headless_only")},
    }


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def _emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return
    for key, value in result.items():
        text = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        )
        print(f"{key}: {text}")


def run(args: argparse.Namespace, deps: DrillDeps | None = None) -> int:  # pylint: disable=too-many-return-statements  # one exit per refusal
    """``ccc update-window-drill`` entry point."""
    deps = deps or DrillDeps()
    modes = [
        m
        for m in ("preflight", "fixtures", "arm", "status", "disarm", "run")
        if getattr(args, m, False)
    ]
    if len(modes) != 1:
        print("error: give exactly one of -P, -F, -a, -s, -u, -r", file=sys.stderr)
        return 2
    mode = modes[0]
    try:
        if mode == "run":
            return fire(deps)
        if mode == "fixtures":
            specs = build_specs(deps, args)
            _write_json(deps.home() / FIXTURES_FILE, specs)
            _emit({"recorded": str(deps.home() / FIXTURES_FILE), **specs}, args.json)
            return 0
        if mode == "preflight":
            rc, report = preflight(deps, build_specs(deps, args))
            _emit(report, args.json)
            return rc
        if mode == "arm":
            result = arm(deps, args.time)
            for warning in result["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
            _emit(result, args.json)
            return 0
        _emit(status(deps) if mode == "status" else disarm(deps), args.json)
        return 0
    except (DrillError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
