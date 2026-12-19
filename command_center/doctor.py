#!/usr/bin/env python3
"""``ccc doctor`` — a read-only health check of the ccc install and its environment.

Prints a sectioned ✅ / ⚠️ / ❌ / − report (− = not applicable / feature disabled, ⚠️ =
a non-failing warning) and exits 0 when nothing is broken, 1 when any ❌ is present. It
mutates nothing and works with no config at all (a fresh machine) — it states what is
missing without crashing.

The report is built by the pure :func:`build_report` (easy to test); :func:`run` renders
it and returns the exit code.
"""

# `_section_fast_path` reads `cli._HOT_SUBCOMMANDS` through a LAZY import, exactly as
# `cli.cmd_doctor` imports this module — two deliberate function-local edges, never an
# import-time cycle (pylint only sees the pair).
# pylint: disable=cyclic-import,too-many-lines  # one module per report: every section lives here

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config, install, scrub

# The command-text analysis behind "duplicate hook path" and the Spawn-fast-path section
# lives in :mod:`command_center.hookroutes` — the ``install-hooks`` preflight answers
# "does this foreign hook also spawn `ccc hook`?" from the same helpers, and neither of
# them may import the other. ``doctor._foreign_ccc_calls`` stays the address it was.
from .hookroutes import _foreign_ccc_calls, foreign_hook_routes

OK, FAIL, NA, WARN = "ok", "fail", "na", "warn"
_SYMBOL = {OK: "✅", FAIL: "❌", NA: "−", WARN: "⚠️"}

#: Claude Code's own hook timeout when an entry declares none (seconds). A Stop hook may
#: therefore run this long even where settings.json says nothing at all.
CLAUDE_HOOK_DEFAULT_TIMEOUT_SEC = 60
#: The managed-settings file an administrator can deploy — a hook scope ccc can neither
#: read nor enumerate. Module-level so tests can point them somewhere hermetic.
_MANAGED_SETTINGS_DARWIN = Path("/Library/Application Support/ClaudeCode/managed-settings.json")
_MANAGED_SETTINGS_POSIX = Path("/etc/claude-code/managed-settings.json")


def _managed_settings_path() -> Path:
    """Where a managed-settings file would live on this platform."""
    return _MANAGED_SETTINGS_DARWIN if sys.platform == "darwin" else _MANAGED_SETTINGS_POSIX


@dataclass
class Check:
    status: str  # OK | FAIL | NA | WARN (shown, never changes the exit code)
    label: str
    detail: str = ""


@dataclass
class Section:
    title: str
    checks: list[Check] = field(default_factory=list)


@dataclass
class Report:
    sections: list[Section]

    @property
    def exit_code(self) -> int:
        """1 if any check failed, else 0."""
        return 1 if any(c.status == FAIL for s in self.sections for c in s.checks) else 0

    @property
    def warnings(self) -> int:
        """Number of ⚠️ checks (they never change :attr:`exit_code`)."""
        return sum(c.status == WARN for s in self.sections for c in s.checks)


def _claude_version() -> str:
    try:
        proc = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (proc.stdout or proc.stderr or "").strip()
    return text.splitlines()[0] if text else ""


def _app_present(bundle: str) -> bool:
    """*bundle* (``iTerm.app``) under /Applications or ~/Applications (macOS only; a file
    check, never an Apple event)."""
    if sys.platform != "darwin":
        return False
    return any(
        (base / bundle).exists() for base in (Path("/Applications"), Path.home() / "Applications")
    )


def _iterm2_present() -> bool:
    return _app_present("iTerm.app")


def _ghostty_present() -> bool:
    return _app_present("Ghostty.app")


def _section_core() -> Section:
    section = Section("Core")
    if shutil.which("claude"):
        version = _claude_version()
        section.checks.append(Check(OK, "claude CLI on PATH", version or "version unknown"))
    else:
        section.checks.append(Check(FAIL, "claude CLI on PATH", "not found — install Claude Code"))
    cfg_path = config.config_path()
    if cfg_path.exists():
        section.checks.append(Check(OK, "config.toml", str(cfg_path)))
    else:
        section.checks.append(Check(NA, "config.toml", "absent — using built-in defaults"))
    return section


def _section_wiring() -> Section:
    section = Section("Wiring (settings.json)")
    settings = install.load_settings()
    section.checks.append(_hooks_wired_check(settings))
    section.checks.append(_duplicate_hook_path_check(settings))

    state = install.statusline_state(settings)
    if state == "direct":
        section.checks.append(Check(OK, "statusline wired", "direct ccc command"))
    elif state == "chain":
        section.checks.append(Check(OK, "statusline wired", "chained after another statusline"))
    elif state == "foreign":
        section.checks.append(
            Check(
                FAIL,
                "statusline wired",
                "a non-ccc statusLine is set (ccc install-statusline --chain)",
            )
        )
    else:
        section.checks.append(Check(FAIL, "statusline wired", "none — run ccc install-statusline"))
    section.checks.append(_stop_hook_timeout_coverage_check(settings))
    return section


def _hooks_wired_check(settings: dict) -> Check:
    """Is EXACTLY ccc's wiring in place — every entry once, no extra ccc entry? (tp#222)

    Counted, not set-compared: two identical ``ccc hook stop`` entries are a double-run
    (Claude Code executes every entry wired on an event), and a set of hook-args cannot
    see the difference. Missing entries stay the louder finding — they mean ccc is half
    wired — so they are reported first.
    """
    wired = install.installed_hook_wiring(settings)
    if not wired:
        return Check(FAIL, "hooks wired", "none — run ccc install-hooks")
    expected: Counter[tuple[str, str | None, str]] = Counter(install.HOOK_SPEC)
    missing = expected - wired
    if missing:
        names = ", ".join(sorted({arg for _event, _matcher, arg in missing}))
        return Check(FAIL, "hooks wired", f"partial — missing: {names} (ccc install-hooks)")
    extra = wired - expected
    if extra:
        keys = sorted(extra, key=lambda k: (k[0], k[2], k[1] or ""))
        detail = ", ".join(
            f"{event}/{arg} ×{wired[(event, matcher, arg)]}" for event, matcher, arg in keys
        )
        return Check(
            FAIL, "hooks wired", f"duplicate/unexpected ccc entries: {detail} (ccc install-hooks)"
        )
    return Check(
        OK, "hooks wired", f"all {len(set(install.ALL_HOOK_ARGS))} ccc events, each exactly once"
    )


def _duplicate_hook_path_check(settings: dict) -> Check:
    """Is ccc's own wiring the ONLY path to ``ccc hook``? (tp#222)

    A hand-wired forwarder (``cc-hook.sh <event>`` whose body calls ``ccc hook "$1"``)
    is FOREIGN to the installer, which preserves foreign hooks by contract — so it sits
    next to ccc's entries and every event it is wired on runs ccc twice, with nothing
    saying so. ``install-hooks`` refuses to install next to one; this names it after the
    fact. A foreign command whose route cannot be resolved is − (informational).
    """
    label = "duplicate hook path"
    offenders, indeterminate = foreign_hook_routes(
        install.hook_commands(settings),
        install._is_ccc_hook_command,  # pylint: disable=protected-access
    )
    if offenders:
        return Check(
            FAIL,
            label,
            f"forwarder(s) to `ccc hook`: {', '.join(offenders)} — every event they carry "
            "runs ccc twice; remove them, ccc install-hooks owns the wiring",
        )
    if indeterminate:
        return Check(
            NA,
            label,
            f"{len(indeterminate)} foreign hook command(s) unresolved (dynamic shell construct)",
        )
    return Check(OK, label, "none — ccc's entries are the only path to `ccc hook`")


def _stop_coverage_blocker(
    settings: dict, details: list[tuple[str, str | None, str, int | None, str]]
) -> str:
    """Why the Stop-hook timeout coverage cannot be PROVEN COMPLETE — ``""`` when it can.

    Three ways to be blind: a Stop entry that is not a readable ``command``, an enabled
    plugin (its hooks live in the plugin's own ``hooks.json`` — measured: the
    ``openai-codex`` plugin registers a ``Stop`` hook), or a managed-settings file. The
    returned reason is a bare clause, composed by the caller — because being blind to ONE
    scope never makes a readable, over-long hook safe: an unreadable scope can only push the
    true maximum HIGHER, so a FAIL from the readable scopes still stands and is reported.
    """
    unreadable = [d for d in details if d[4] != "command" or not d[2].strip()]
    if unreadable:
        count = len(unreadable)
        return (
            f"{count} Stop {'entry' if count == 1 else 'entries'} ccc cannot read "
            "(not a command entry / empty command)"
        )
    plugins = settings.get("enabledPlugins")
    if isinstance(plugins, dict) and plugins:
        count = len(plugins)
        return (
            f"{count} enabled {'plugin' if count == 1 else 'plugins'} may add Stop hooks "
            "ccc cannot read"
        )
    managed = _managed_settings_path()
    try:
        present = managed.is_file()
    except OSError:
        present = False
    if present:
        return f"managed settings ({managed}) may add Stop hooks ccc cannot read"
    return ""


def _stop_hook_timeout_coverage_check(settings: dict) -> Check:
    """Can a foreign Stop hook still be running when the lock lease expires?

    Registration order proves nothing — Claude Code runs every hook of one event in
    PARALLEL — so the meaningful question is the WINDOW, not the position: ``release-locks``
    LEASES the session's file locks for ``stop_barrier_wait_sec``
    (:meth:`command_center.store.Store.protect_locks`), and a foreign Stop hook (an
    auto-commit, a linter sweep) still running when that lease expires can be writing a file
    a peer is already allowed to edit again. This compares the longest DECLARED foreign Stop
    timeout — an omitted one means Claude Code's own
    :data:`CLAUDE_HOOK_DEFAULT_TIMEOUT_SEC` — against that window, and says plainly that a
    declared timeout is an upper bound, never proof that the hook finished.

    A readable breach is reported FIRST, even when a scope is unreadable
    (:func:`_stop_coverage_blocker`): an invisible plugin scope cannot make a visible 300 s
    hook safe, it can only raise the true maximum further, so the blocker is appended to the
    FAIL instead of hiding it. Only when nothing readable breaches the window does a blocker
    turn the check NA — carrying what IS measurable, so the reader still learns the longest
    readable timeout. NA also when ``release-locks`` is not wired at all (no window to
    compare against).
    """
    label = "Stop-hook timeout coverage"
    details = install.hook_entry_details(settings, "Stop")
    is_ccc = install._ccc_hook_arg  # pylint: disable=protected-access
    if not any(is_ccc(command) == "release-locks" for _e, _m, command, _t, _k in details):
        return Check(NA, label, "ccc release-locks not wired")
    barrier = config.load_config().stop_barrier_wait_sec
    foreign = [
        (timeout if timeout is not None else CLAUDE_HOOK_DEFAULT_TIMEOUT_SEC, command)
        for _e, _m, command, timeout, _k in details
        if is_ccc(command) is None
    ]
    blocker = _stop_coverage_blocker(settings, details)
    longest, name = 0, ""
    if foreign:
        longest, command = max(foreign, key=lambda item: item[0])
        name = install.hook_command_name(command)
    if foreign and longest > barrier:
        detail = (
            f"{name} may run {longest}s > stop_barrier_wait_sec ({barrier}s) — the lock "
            "lease can expire while that hook is still writing the session's files "
            "(raise stop_barrier_wait_sec)"
        )
        return Check(FAIL, label, f"{detail} (and {blocker})" if blocker else detail)
    measured = (
        f"longest readable foreign Stop timeout {longest}s ({name}) <= "
        f"stop_barrier_wait_sec ({barrier}s)"
        if foreign
        else f"no readable foreign Stop hooks; the lock lease covers {barrier}s"
    )
    if blocker:
        return Check(NA, label, f"cannot prove coverage: {blocker}; {measured}")
    if not foreign:
        return Check(
            OK,
            label,
            f"no foreign Stop hooks; the lock lease covers {barrier}s "
            "(a declared timeout is an upper bound, not proof a hook finished)",
        )
    return Check(
        OK,
        label,
        f"{measured} — a declared timeout is an upper bound, NOT proof the hook finished",
    )


# --------------------------------------------------------------------------- #
# spawn fast path (which ccc subcommands the wiring spawns, and how they parse)
# --------------------------------------------------------------------------- #
def _spawned_ccc_subcommands(settings: dict) -> tuple[list[str], bool]:
    """Which ccc subcommands the wiring in *settings* spawns (first-seen order).

    ccc's OWN wiring is read from structured knowledge, never by parsing text: a
    ``direct`` / ``chain`` statusLine spawns ``statusline`` by construction, and a hook
    command the installer's recognizer owns spawns ``hook``. Only FOREIGN wiring — a
    third-party statusLine, a hook ccc does not own — is inspected as text.
    """
    names: dict[str, None] = {}
    indeterminate = False
    statusline = settings.get("statusLine")
    command = str(statusline.get("command", "")) if isinstance(statusline, dict) else ""
    if install.statusline_state(settings) in ("direct", "chain"):
        names["statusline"] = None
    elif command:
        found, unknown = _foreign_ccc_calls(command)
        names.update(dict.fromkeys(found))
        indeterminate = indeterminate or unknown
    for hook_command in install.hook_commands(settings):
        if install._ccc_hook_arg(hook_command):  # pylint: disable=protected-access
            names["hook"] = None
            continue
        found, unknown = _foreign_ccc_calls(hook_command)
        names.update(dict.fromkeys(found))
        indeterminate = indeterminate or unknown
    return list(names), indeterminate


def _section_fast_path() -> Section:
    """Does every ccc command the wiring spawns get the short parser? (tp#115)

    The status line and the hooks spawn ccc hundreds of times a minute, where building
    all ~80 subparsers is pure overhead; ``cli._HOT_SUBCOMMANDS`` is the set that skips
    it. This section names the subcommands the live wiring actually spawns and whether
    each one is on that fast path — so a new high-frequency external call that misses it
    is visible without reading any code. Purely informational: never ❌.
    """
    from . import cli  # pylint: disable=import-outside-toplevel

    section = Section("Spawn fast path")
    names, indeterminate = _spawned_ccc_subcommands(install.load_settings())
    for name in names:
        if name in cli._HOT_SUBCOMMANDS:  # pylint: disable=protected-access
            section.checks.append(Check(OK, f"ccc {name}", "short parser"))
        else:
            section.checks.append(
                Check(NA, f"ccc {name}", "full parser — fine unless spawned every few seconds")
            )
    if indeterminate:
        section.checks.append(
            Check(NA, "spawned ccc commands", "indeterminate (dynamic shell construct)")
        )
    if not names and not indeterminate:
        section.checks.append(Check(NA, "spawned ccc commands", "none found in statusLine/hooks"))
    return section


def _section_daemon() -> Section:
    section = Section("Daemon")
    if sys.platform == "darwin":
        from . import launchd  # pylint: disable=import-outside-toplevel

        if launchd.is_loaded():
            section.checks.append(Check(OK, "launchd agent loaded", launchd.label()))
        elif launchd.is_installed():
            section.checks.append(
                Check(FAIL, "launchd agent", "installed but not loaded (launchctl load)")
            )
        else:
            section.checks.append(
                Check(FAIL, "launchd agent", "not installed — ccc daemon --install")
            )
        section.checks.append(_panel_server_check())
        section.checks.append(_await_poller_check())
        return section
    if sys.platform.startswith("linux"):
        from . import systemdunit  # pylint: disable=import-outside-toplevel

        if systemdunit.is_active():
            section.checks.append(
                Check(OK, "systemd --user timer active", f"{systemdunit.label()}.timer")
            )
        elif systemdunit.is_installed():
            section.checks.append(
                Check(FAIL, "systemd --user timer", "installed but not active (systemctl --user)")
            )
        else:
            section.checks.append(
                Check(FAIL, "systemd --user timer", "not installed — ccc daemon --install")
            )
        section.checks.append(_await_poller_check())
        return section
    section.checks.append(Check(NA, "daemon service", "no launchd/systemd on this platform"))
    return section


def _await_poller_check() -> Check:
    """The ``ccc await`` poller (60 s), checked independently of the daemon it ships with.

    Missing = FAIL with the fix; ``ccc await`` then still works through the daemon's
    slower pass, which the detail says so the row is not read as "await is broken".
    """
    from . import service  # pylint: disable=import-outside-toplevel

    if service.poller_active():
        return Check(OK, "await poller", "`ccc await -r` every 60 s")
    if service.poller_installed():
        return Check(FAIL, "await poller", "installed but not loaded/active")
    return Check(
        FAIL,
        "await poller",
        "not installed — ccc daemon --install (until then the daemon pass is the backstop)",
    )


def _panel_server_check() -> Check:
    """The optional resident panel server (tp#70): NA when not installed (it is opt-in).

    OK = installed, alive, ``ready``/``busy`` and running the current code; FAIL =
    installed but dead / not running, ``degraded`` (chords fall back cold), or a stale
    ``code_stamp`` after an edit to the editable install.
    """
    from . import launchd, panelserver  # pylint: disable=import-outside-toplevel

    if not launchd.panel_server_plist_path().exists():
        return Check(NA, "panel server", "not installed — optional: ccc panel-server --install")
    verdict, detail = panelserver.status_line()
    if verdict == "ok":
        return Check(OK, "panel server", detail)
    if verdict == "absent":
        detail = "installed but not running — ccc panel-server --start"
    return Check(FAIL, "panel server", detail)


#: macOS's Automation (TCC) store; the Apple-events grant that gates every AppleScript to iTerm2.
_TCC_DB = Path.home() / "Library" / "Application Support" / "com.apple.TCC" / "TCC.db"
_ITERM_BUNDLE_ID = "com.googlecode.iterm2"
#: Ghostty's bundle id; mirrors ``terminal.GHOSTTY_BUNDLE_ID`` (pinned by a test) so this
#: module keeps importing ``terminal`` lazily.
_GHOSTTY_BUNDLE_ID = "com.mitchellh.ghostty"


def _tcc_apple_events_grant(
    client: str, db: Path | None = None, *, bundle_id: str = _ITERM_BUNDLE_ID
) -> str:
    """macOS's Automation verdict for executable *client* (a real path) → *bundle_id*
    (iTerm2 by default; keyword-only, so positional *db* callers keep working).

    ``"allowed"`` / ``"denied"`` / ``"unknown"`` (no row — never asked, so the first
    launch will prompt) / ``"unreadable"`` (db absent or protected, or a schema this
    reader does not know). Read-only (``mode=ro`` URI); never raises. The TCC schema
    is Apple-private, so anything unexpected degrades to ``"unreadable"`` rather than
    a wrong verdict.
    """
    import sqlite3  # pylint: disable=import-outside-toplevel

    path = db or _TCC_DB
    if not path.exists():
        return "unreadable"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        try:
            rows = conn.execute(
                "SELECT auth_value FROM access WHERE service = 'kTCCServiceAppleEvents' "
                "AND client = ? AND indirect_object_identifier = ?",
                (client, bundle_id),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return "unreadable"
    if not rows:
        return "unknown"
    values = {row[0] for row in rows}
    if values & {2, 3}:  # 2 = allowed, 3 = limited
        return "allowed"
    if 0 in values:
        return "denied"
    return "unknown"


def _iterm_api_server_enabled() -> bool | None:
    """iTerm2's "Enable Python API" preference; ``None`` when it cannot be read."""
    argv = ["defaults", "read", _ITERM_BUNDLE_ID, "EnableAPIServer"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() == "1" if proc.returncode == 0 else None


#: A recorded channel-health row younger than this is trusted; older → probe once.
CHANNEL_HEALTH_FRESH_SEC = 3600


def _recorded_channel_health() -> dict[str, Any] | None:
    """The ``ccc await`` poller's last channel-health record, or ``None`` (best effort)."""
    try:
        from .store import Store  # pylint: disable=import-outside-toplevel

        with Store() as store:
            return store.channel_health()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def _delivery_channels_check(now: float | None = None) -> Check:
    """Can ``ccc await`` type into a live tab? (``terminal.send_text_via``'s two rungs.)

    ❌ when BOTH the Python API and AppleScript are down (live-tab delivery impossible),
    ⚠️ when only the Python API is down (the AppleScript fallback carries it), ✅ otherwise.
    Reads the poller's record only (that is the process that delivers); without one
    younger than :data:`CHANNEL_HEALTH_FRESH_SEC` the row is − — doctor never probes,
    because a probe is an Apple event to iTerm2 (tp#3396 D8: doctor is passive).
    """
    import time  # pylint: disable=import-outside-toplevel

    from . import await_view  # pylint: disable=import-outside-toplevel

    label = "await live-tab delivery channels"
    now = time.time() if now is None else now
    health = _recorded_channel_health()
    if health is None or not 0 <= now - int(health.get("checked_at") or 0) < (
        CHANNEL_HEALTH_FRESH_SEC
    ):
        return Check(
            NA,
            label,
            "no poller record from the last hour — not probed (doctor sends no Apple events); "
            "the `ccc await` poller records it while a group is active",
        )
    detail = f"{await_view.channel_detail_text(health, now)} [poller record]"
    if not health.get("python_api") and not health.get("applescript"):
        return Check(FAIL, label, f"{detail} — live-tab delivery impossible")
    if not health.get("python_api"):
        return Check(WARN, label, f"{detail} — AppleScript fallback in use")
    return Check(OK, label, detail)


#: The Terminal section's title per configured backend.
_TERMINAL_TITLES = {
    "iterm": "Terminal (iTerm2 launch path)",
    "ghostty": "Terminal (Ghostty launch path)",
    "term-open": "Terminal (term-open launch path)",
    "tmux": "Terminal (tmux launcher)",
}
_GRANT_REMEDY = "re-allow under System Settings › Privacy & Security › Automation"


def _configured_backend(cfg: config.Config) -> str:
    """*cfg*'s ``launcher`` normalized like ``terminal.resolve_backend`` (unknown → iterm),
    silently: the Features section reports an unknown value."""
    from . import terminal  # pylint: disable=import-outside-toplevel

    mode = str(cfg.launcher or terminal.BACKEND_ITERM).strip().lower()
    return mode if mode in terminal.LAUNCHER_MODES else terminal.BACKEND_ITERM


def _caller_in_ghostty(env: dict[str, str] | None = None) -> str:
    """Positive evidence that THIS shell runs in Ghostty (the variable that says so), or
    ``""``. Used only by the doctor mismatch row (tp#3396 D7), never to pick a backend."""
    import os  # pylint: disable=import-outside-toplevel

    env = dict(os.environ) if env is None else env
    if env.get("TERM_PROGRAM", "").strip().lower() == "ghostty":
        return "TERM_PROGRAM=ghostty"
    if env.get("GHOSTTY_RESOURCES_DIR", "").strip():
        return "GHOSTTY_RESOURCES_DIR"
    return ""


def _term_open_check(cfg: config.Config, prefix: str = "") -> Check:
    """OK when ``launcher = "term-open"``'s command (``term_open_cmd``) resolves, else FAIL.

    The launcher owns its terminal's Automation grant and fallback; ``<cmd> probe -j``
    reports them (never run here: the doctor sends no Apple event on its behalf)."""
    from . import termopen  # pylint: disable=import-outside-toplevel

    cmd = str(cfg.term_open_cmd or "").strip() or termopen.DEFAULT_CMD
    argv = termopen.command_argv(cmd)
    label = f"{prefix}{cmd}" if prefix else "term-open launcher"
    if argv is None:
        return Check(FAIL, label, f"{cmd!r} not found (config term_open_cmd) — no tabs open")
    return Check(OK, label, f"{argv[0]} — its terminal and grant: `{cmd} probe -j`")


def _launcher_mismatch_check(backend: str) -> Check | None:
    """WARN when this shell runs in Ghostty while ``launcher`` is not ``ghostty`` (the
    incident: a relay from a Ghostty session under ``launcher = "iterm"``); else ``None``."""
    if backend in ("ghostty", "term-open") or not _caller_in_ghostty():
        return None
    return Check(
        WARN,
        "this shell's terminal",
        f'this shell runs in Ghostty but launcher = "{backend}" — tabs from here may be '
        "refused; run `ccc config set launcher ghostty`",
    )


def _iterm_grant_check(exe: str) -> Check:
    """The Automation grant of *exe* → iTerm2 (the tp#90 row, wording unchanged)."""
    grant = _tcc_apple_events_grant(exe)
    label = "Automation grant → iTerm2 (ccc's interpreter)"
    if grant == "allowed":
        return Check(OK, label, exe)
    if grant == "denied":
        return Check(
            FAIL,
            label,
            f"DENIED for {exe} — every launchd launch of ccc's own agents falls through "
            f"to tmux; {_GRANT_REMEDY}",
        )
    if grant == "unknown":
        return Check(
            NA,
            label,
            f"not yet asked for {exe} — the first launchd launch prompts (10 s), then "
            "falls through to tmux until Allow is clicked; the grant is per executable "
            "path, so a Homebrew/uv python upgrade asks again",
        )
    return Check(
        NA,
        label,
        "TCC.db unreadable — check System Settings › Privacy & Security › Automation",
    )


def _iterm_checks(exe: str) -> list[Check]:
    """The iTerm2 rows (tp#90): grant, Python API server, TCC-free rung, delivery, others."""
    from . import terminal  # pylint: disable=import-outside-toplevel

    checks = [_iterm_grant_check(exe)]
    if _iterm_api_server_enabled():
        checks.append(Check(OK, "iTerm2 Python API server", "enabled"))
    else:
        checks.append(
            Check(
                NA,
                "iTerm2 Python API server",
                "disabled or unknown — the Python-API rung is skipped (AppleScript + tmux remain)",
            )
        )
    if terminal.is_iterm_api_auth_tcc_free():
        checks.append(
            Check(
                OK,
                "Python-API rung TCC-free",
                "iTerm2's disable-automation-auth switch is set",
            )
        )
    else:
        checks.append(
            Check(
                NA,
                "Python-API rung TCC-free",
                "no disable-automation-auth switch — the rung needs the same Automation grant "
                "(it fetches its cookie via AppleScript), so it is skipped once AppleScript failed",
            )
        )
    checks.append(_delivery_channels_check())
    return checks


def _ghostty_drive_check(cfg: config.Config) -> Check:
    """The Ghostty drive helper (config ``term_open_cmd``): ccc types into a Ghostty tab only
    through it. Missing = − : input (send, answer, the park panel's attach) fails, launches
    do not. A file check; the helper is never run here."""
    from . import termopen  # pylint: disable=import-outside-toplevel

    label = "Ghostty drive helper"
    cmd = str(cfg.term_open_cmd or "").strip() or termopen.DEFAULT_CMD
    argv = termopen.command_argv(cmd)
    if argv is None:
        return Check(
            NA,
            label,
            f"{cmd!r} not found (config term_open_cmd) — typing into a Ghostty tab fails "
            "(send, answer, park attach); launches are not affected",
        )
    return Check(OK, label, f"{argv[0]} — types into Ghostty tabs by their tty")


def _ghostty_checks(exe: str, cfg: config.Config) -> list[Check]:
    """The Ghostty rows (tp#3396 B5): app + osascript, ccc's interpreter's grant, the drive
    helper, the proof."""
    checks: list[Check] = []
    present = _ghostty_present()
    if present:
        checks.append(Check(OK, "Ghostty app", "installed"))
    else:
        checks.append(
            Check(
                FAIL,
                "Ghostty app",
                "Ghostty.app not found under /Applications or ~/Applications — "
                'launcher = "ghostty" cannot open tabs',
            )
        )
    if shutil.which("osascript"):
        checks.append(Check(OK, "osascript", "present"))
    else:
        checks.append(Check(FAIL, "osascript", "not found — no Ghostty tabs"))
    if present:
        label = "Automation grant → Ghostty (ccc's interpreter)"
        grant = _tcc_apple_events_grant(exe, bundle_id=_GHOSTTY_BUNDLE_ID)
        if grant == "allowed":
            checks.append(
                Check(OK, label, f"allowed for {exe} — evidence for this executable only")
            )
        elif grant == "denied":
            checks.append(
                Check(
                    FAIL,
                    label,
                    f"DENIED for {exe} — launches by ccc's own agents cannot reach Ghostty; "
                    f"{_GRANT_REMEDY}",
                )
            )
        elif grant == "unknown":
            checks.append(
                Check(
                    NA,
                    label,
                    f"unknown for {exe} — no TCC row (never asked, or granted to another path)",
                )
            )
        else:
            checks.append(
                Check(
                    NA,
                    label,
                    f"unknown for {exe} — TCC.db unreadable (no evidence either way)",
                )
            )
    checks.append(_ghostty_drive_check(cfg))
    checks.append(
        Check(
            NA,
            "proof",
            "prove it from the failing context: `ccc terminal-probe -j` from the Bash or "
            "LaunchAgent that launches; it must report `ghostty`",
        )
    )
    return checks


def _informational(checks: list[Check]) -> list[Check]:
    """*checks* as − rows (an installed but unselected backend never fails or warns)."""
    return [Check(NA, c.label, f"(not selected) {c.detail}".rstrip()) for c in checks]


def _section_terminal(cfg: config.Config | None = None) -> Section:
    """The configured backend's launch path (tp#90, tp#3396 B5): can a launch reach a tab?

    Passive (tp#3396 D8): file checks, the read-only TCC store and ``defaults read`` only —
    never an Apple event, so reading the report opens no app and triggers no prompt.

    Reports the Automation grant for **ccc's own interpreter** — the responsible
    executable of ccc's own LaunchAgents (``~/.local/bin/ccc`` resolves to it), and
    therefore what decides whether ``ccc sync-future``'s launches land in a tab. That is
    evidence for THAT executable only: a job launched by ANOTHER program (gitlab-ci-watch's
    poller) is judged on its own executable, which this section cannot know — prove it
    dynamically (``ccc terminal-probe -j`` from its LaunchAgent). ❌ only for an explicit
    denial or a missing app/osascript under ``ghostty``; a never-asked path or an
    unreadable store is − (unknown). The iTerm2 rows are informational (−) when iTerm2 is
    installed but not selected. A ⚠️ mismatch row fires when this shell runs in Ghostty
    while ``launcher`` is not ``ghostty``.
    """
    import os  # pylint: disable=import-outside-toplevel

    cfg = cfg if cfg is not None else config.load_config()
    backend = _configured_backend(cfg)
    section = Section(_TERMINAL_TITLES[backend])
    if sys.platform != "darwin":
        name = "Ghostty" if backend == "ghostty" else "iTerm2"
        detail = "not macOS — tmux launcher" if backend != "tmux" else "not macOS"
        section.checks.append(Check(NA, f"{name} launcher", detail))
        return section
    mismatch = _launcher_mismatch_check(backend)
    if mismatch is not None:
        section.checks.append(mismatch)
    exe = os.path.realpath(sys.executable)

    if backend == "ghostty":
        section.checks.extend(_ghostty_checks(exe, cfg))
    elif backend == "term-open":
        section.checks.append(_term_open_check(cfg))
    elif backend == "tmux":
        section.checks.append(
            Check(NA, "tmux launcher", 'launcher = "tmux" — jobs open in the tmux session')
        )
    if backend != "iterm":
        if _iterm2_present():
            section.checks.extend(_informational(_iterm_checks(exe)))
        return section

    if not _iterm2_present():
        section.checks.append(
            Check(
                NA,
                "iTerm2 launcher",
                "iTerm2 not detected — launches fall through to tmux",
            )
        )
        return section
    section.checks.extend(_iterm_checks(exe))
    section.checks.append(
        Check(
            NA,
            "other launchd launchers",
            "a job launched by another program is judged on THAT executable — prove it with "
            "`ccc terminal-probe -j` from its own LaunchAgent (gitlab-ci-watch: "
            "tests/acceptance/launchd_tab_probe.sh)",
        )
    )
    return section


def _readable(path: Path) -> bool:
    """True when *path* exists and this process can actually open it for reading."""
    try:
        with path.open("rb"):
            return True
    except OSError:
        return False


def _launch_secret_check_line(cfg: config.Config) -> Check:
    """Whether the launch credential check is armed; the label carries the state.

    One grep (``launch secret check: armed``) proves the running code knows the key (an
    older install's ``load_config`` silently drops it). Disarmed is informational (−).
    """
    if not config.launch_secret_check_armed(cfg):
        return Check(NA, "launch secret check: disarmed", "launch_secret_check = false")
    return Check(OK, "launch secret check: armed", "launch_secret_check = true")


def _scrubber_check(cfg: config.Config) -> Check:
    """The credential scrubber the launch credential check runs: resolvable or not.

    Probed only while :func:`config.launch_secret_check_armed`; an unresolvable command
    is ❌ (every toggle launch would be refused, silent at runtime otherwise).
    """
    label = "launch check → scrubber"
    if not config.launch_secret_check_armed(cfg):
        return Check(NA, label, "disabled")
    resolution = scrub.resolve_scrubber(cfg.mirror_scrub_cmd)
    if not resolution.ok or resolution.scrubber is None:
        return Check(FAIL, label, resolution.reason)
    return Check(OK, label, resolution.scrubber.executable)


def _section_features(  # pylint: disable=too-many-branches,too-many-statements
    cfg: config.Config,
) -> Section:
    section = Section("Features & dependencies")
    if cfg.llm_custom_command.strip():
        section.checks.append(Check(OK, "LLM router", "llm_custom_command configured"))
    else:
        section.checks.append(Check(NA, "LLM router", "llm_custom_command is empty"))

    if cfg.copilot_usage:
        if shutil.which("gh"):
            section.checks.append(Check(OK, "copilot_usage → gh", "GitHub CLI on PATH"))
        else:
            section.checks.append(
                Check(FAIL, "copilot_usage → gh", "gh not found (uv tool install gh?)")
            )
    else:
        section.checks.append(Check(NA, "copilot_usage → gh", "disabled"))

    # The live Codex fetch is authorized by the ChatGPT token `codex login` writes into
    # each CODEX_HOME's auth.json; without a readable one the endpoint can only 401, so
    # check every configured home by name (the label is what `ccc codex-usage -a` takes).
    if cfg.codex_usage:
        for label, home in config.codex_homes().items():
            auth = home / "auth.json"
            check_label = f"codex_usage → auth.json ({label})"
            if _readable(auth):
                section.checks.append(Check(OK, check_label, str(auth)))
            else:
                section.checks.append(
                    Check(
                        FAIL, check_label, f"{auth} not readable (CODEX_HOME={home} codex login?)"
                    )
                )
    else:
        section.checks.append(Check(NA, "codex_usage → auth.json", "disabled"))

    if cfg.resume_halted:
        from . import resume  # pylint: disable=import-outside-toplevel

        script = resume._resolve_continue_script(cfg)  # pylint: disable=protected-access
        if script:
            section.checks.append(Check(OK, "resume_halted → session-continue", script))
        else:
            section.checks.append(
                Check(
                    FAIL,
                    "resume_halted → session-continue",
                    "claude-session-continue not resolvable",
                )
            )
    else:
        section.checks.append(Check(NA, "resume_halted → session-continue", "disabled"))

    if config.vault_features_on(cfg):
        vault = Path(cfg.vault_root).expanduser()
        if vault.is_dir():
            section.checks.append(Check(OK, "vault features → vault_root", str(vault)))
        else:
            section.checks.append(
                Check(FAIL, "vault features → vault_root", f"{vault} does not exist")
            )
    else:
        section.checks.append(Check(NA, "vault features → vault_root", "disabled"))

    section.checks.append(_launch_secret_check_line(cfg))
    section.checks.append(_scrubber_check(cfg))

    if cfg.launcher == "iterm":
        if shutil.which("osascript"):
            section.checks.append(Check(OK, "launcher=iterm → osascript", "present"))
        else:
            section.checks.append(
                Check(FAIL, "launcher=iterm → osascript", "not found (tmux fallback engages)")
            )
    elif cfg.launcher == "ghostty":
        if shutil.which("osascript"):
            section.checks.append(Check(OK, "launcher=ghostty → osascript", "present"))
        else:
            section.checks.append(
                Check(FAIL, "launcher=ghostty → osascript", "not found (no Ghostty tabs)")
            )
    elif cfg.launcher == "term-open":
        section.checks.append(_term_open_check(cfg, prefix="launcher=term-open → "))
    elif cfg.launcher == "tmux":
        if shutil.which("tmux"):
            section.checks.append(Check(OK, "launcher=tmux → tmux", "present"))
        else:
            section.checks.append(Check(FAIL, "launcher=tmux → tmux", "tmux not found"))
    else:
        section.checks.append(Check(NA, f"launcher={cfg.launcher}", "unknown launcher"))

    # Informational only (peek / jump degrade gracefully without iTerm2).
    if _iterm2_present():
        section.checks.append(Check(OK, "iTerm2 (peek/jump)", "installed"))
    else:
        section.checks.append(Check(NA, "iTerm2 (peek/jump)", "not detected — peek/jump degrade"))
    section.checks.extend(_await_dep_checks())
    section.checks.extend(_pinned_await_checks())
    return section


def _await_dep_checks() -> list[Check]:
    """One row per ``ccc await`` probe CLI, resolved passively (env override → ``$PATH``).

    Never runs the CLI (``ccc init --minimal`` runs doctor too); the ``-h`` capability
    probe stays at arm time. Unusable = ⚠️, never ❌: these are personal, opt-in helpers a
    public install legitimately lacks, but a clean "all good" would hide them.
    """
    from . import external_deps  # pylint: disable=import-outside-toplevel

    checks: list[Check] = []
    for name, needed_for in external_deps.AWAIT_PROBE_DEPS.values():
        dep = external_deps.EXTERNAL_DEPS[name]
        label = f"await {needed_for.rsplit(' ', 1)[-1]} → {name}"
        try:
            verdict = external_deps.await_dep_path(name)
        except Exception as exc:  # pylint: disable=broad-exception-caught  # one row, not the report
            checks.append(Check(WARN, label, f"check failed: {exc}"))
            continue
        if not verdict.problem:
            checks.append(
                Check(OK, label, f"{verdict.path} (path only; capability checked at arm time)")
            )
            continue
        where = f"{verdict.path}: " if verdict.path else ""
        checks.append(
            Check(
                WARN,
                label,
                f"{where}{verdict.problem} — set {dep.env} or put {dep.command} on $PATH; "
                f"needed only by `{needed_for}`",
            )
        )
    return checks


def _blocked_source_check(
    label: str, exe: str, problem: str, group_id: int, group_state: str
) -> Check:
    """⚠️ for a ``blocked`` source whose group can still resume, with the remedy it allows.

    A spawn failure blocks a source for good (restoring the file does not unblock it), and
    ``ccc await -R`` accepts only a BLOCKED group — so an armed/grace group needs a re-arm.
    """
    state = f"path {problem}" if problem else "path usable now"
    if group_state == "blocked":
        remedy = (
            f"restore the path, then `ccc await -R {group_id}`"
            if problem
            else f"`ccc await -R {group_id}` retries it"
        )
    else:
        remedy = (
            f"`-R` only works on a blocked group — `ccc await -d {group_id}` and re-arm "
            "(new baseline)"
        )
    return Check(WARN, label, f"blocked; {exe or 'no pinned path'}: {state} — {remedy}")


def _pinned_await_checks() -> list[Check]:  # pylint: disable=too-many-locals
    """The CLI paths already pinned in still-probed ``ccc await`` sources.

    Opens the store read-only (never ``Store()``, whose open runs DDL and migrations);
    an absent DB or one without the await tables yields no rows. A source still probed
    (``armed`` in an ``armed``/``grace`` group) with an unusable path is ❌ — it fails at
    its next pass and changing the env var does not re-pin it. A ``blocked`` source in a
    group that can still resume is ⚠️ with the remedy its group state allows.
    """
    import json  # pylint: disable=import-outside-toplevel
    import sqlite3  # pylint: disable=import-outside-toplevel

    from . import external_deps  # pylint: disable=import-outside-toplevel

    path = config.db_path()
    if not path.exists():
        return []
    kinds = tuple(external_deps.AWAIT_PROBE_DEPS)
    marks = ", ".join("?" for _ in kinds)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('await_groups', 'await_sources')"
                )
            }
            if len(tables) < 2:
                return []
            rows = conn.execute(
                "SELECT s.id, s.kind, s.spec, s.state, g.id, g.state, g.winner_source_id "
                "FROM await_sources s JOIN await_groups g ON g.id = s.group_id "
                f"WHERE s.kind IN ({marks}) ORDER BY g.id, s.id",
                kinds,
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return [Check(WARN, "await sources", f"could not be checked — {exc}")]

    checks: list[Check] = []
    usable: set[str] = set()
    problems: dict[str, str] = {}
    for source_id, kind, spec_text, source_state, group_id, group_state, winner in rows:
        probed = source_state == "armed" and group_state in ("armed", "grace")
        resumable = source_state == "blocked" and (
            group_state in ("armed", "grace") or (group_state == "blocked" and winner is None)
        )
        if not (probed or resumable):
            continue
        try:
            spec = json.loads(spec_text)
        except ValueError:
            spec = None
        exe = spec.get("exe") if isinstance(spec, dict) else None
        key = exe if isinstance(exe, str) else ""
        if key not in problems:
            problems[key] = external_deps.pinned_path_problem(exe)
        problem = problems[key]
        env = external_deps.EXTERNAL_DEPS[external_deps.AWAIT_PROBE_DEPS[kind][0]].env
        label = f"await group {group_id} source {source_id} ({kind})"
        shown = f"{key} {problem}" if key else problem
        if probed:
            if problem:
                checks.append(
                    Check(
                        FAIL,
                        label,
                        f"{shown} — restore that exact path (the source is pinned to it; "
                        f"changing {env} does not re-pin) or `ccc await -d {group_id}` and "
                        "re-arm",
                    )
                )
            else:
                usable.add(key)
            continue
        checks.append(_blocked_source_check(label, key, problem, group_id, group_state))
    if usable and not any(c.status == FAIL for c in checks):
        checks.insert(
            0,
            Check(
                OK,
                "armed await sources",
                f"{len(usable)} pinned path(s) usable (path only)",
            ),
        )
    return checks


def build_report(cfg: config.Config | None = None) -> Report:
    """Assemble the full doctor report (pure; no output)."""
    cfg = cfg or config.load_config()
    return Report(
        [
            _section_core(),
            _section_wiring(),
            _section_fast_path(),
            _section_daemon(),
            _section_terminal(cfg),
            _section_features(cfg),
        ]
    )


def render(report: Report) -> str:
    """Render *report* as the sectioned ✅ / ❌ / − text block."""
    lines: list[str] = []
    for section in report.sections:
        lines.append(f"\n{section.title}")
        for check in section.checks:
            symbol = _SYMBOL.get(check.status, "?")
            suffix = f"  — {check.detail}" if check.detail else ""
            lines.append(f"  {symbol} {check.label}{suffix}")
    if report.exit_code:
        lines.append("\n❌ ccc doctor: issues found (see ❌ above)")
    elif report.warnings:
        lines.append(f"\n⚠️ ccc doctor: {report.warnings} warning(s) (see ⚠️ above)")
    else:
        lines.append("\n✅ ccc doctor: all good")
    return "\n".join(lines).lstrip("\n")


def run(cfg: config.Config | None = None) -> int:
    """Print the doctor report and return its exit code (0 = healthy, 1 = ❌ present)."""
    report = build_report(cfg)
    print(render(report))
    return report.exit_code
