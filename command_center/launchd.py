#!/usr/bin/env python3
"""Generate / install the launchd agents that run ``ccc daemon`` and ``ccc quota -P``.

macOS only. ``install()`` writes ``~/Library/LaunchAgents/<label>.plist`` for the
periodic daemon AND ``<prefix>.ccc-quota-probe.plist`` for the hourly OpenCode free-tier
probe (:mod:`command_center.quota_probe`), and loads both; ``uninstall()`` unloads and
removes both. The plist sets an explicit
PATH so the daemon can find ``ccc``, ``pgrep``, ``osascript`` and ``claude``
under launchd's minimal environment.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import config

# Uniform running/not-running badges, shared by the TUI help topic and Settings so
# every "is this process up?" indicator reads identically.
RUNNING_BADGE = "✅ (running)"
NOT_RUNNING_BADGE = "❌ (not running)"


def label(cfg: config.Config | None = None) -> str:
    """The launchd agent label for the periodic ``ccc daemon`` job (``launchd_label``)."""
    return (cfg or config.load_config()).launchd_label


def future_sync_label(cfg: config.Config | None = None) -> str:
    """Label for the WatchPaths future-sync agent: ``<launchd_label minus its last
    dot-segment>`` + ``.ccc-future-sync`` (``com.example.claude-command-center`` →
    ``com.example.ccc-future-sync``), the same scheme as :func:`quota_probe_label` and
    as the systemd unit, and the label the installed agent has always used."""
    base = label(cfg)
    return f"{base.rpartition('.')[0] or base}.ccc-future-sync"


def future_sync_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the future-sync agent's plist lives."""
    return _plist_path(future_sync_label(cfg))


#: How often the quota-probe agent runs ``ccc quota -P``: one free request an hour.
QUOTA_PROBE_INTERVAL_SEC = 3600


def quota_probe_label(cfg: config.Config | None = None) -> str:
    """Label for the hourly probe agent: ``<launchd_label minus its last dot-segment>`` +
    ``.ccc-quota-probe`` (``com.example.claude-command-center`` →
    ``com.example.ccc-quota-probe``, under the same reverse-DNS prefix as the install)."""
    base = label(cfg)
    return f"{base.rpartition('.')[0] or base}.ccc-quota-probe"


def quota_probe_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the probe agent's plist lives; its presence is what "installed" means."""
    return _plist_path(quota_probe_label(cfg))


#: How often the ``ccc await`` poller runs ``ccc await -r`` (an idle tick costs one query).
AWAIT_POLLER_INTERVAL_SEC = 60


def await_poller_label(cfg: config.Config | None = None) -> str:
    """Label for the ``ccc await`` poller agent: ``<launchd_label>.await``."""
    return f"{label(cfg)}.await"


def await_poller_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the poller agent's plist lives; its presence is what "installed" means."""
    return _plist_path(await_poller_label(cfg))


def tab_watch_label(cfg: config.Config | None = None) -> str:
    """Label for the resident ``ccc tab-symbol --watch`` agent (``<prefix>.ccc-tab-watch``)."""
    base = label(cfg)
    return f"{base.rpartition('.')[0] or base}.ccc-tab-watch"


def tab_watch_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the tab-watch agent's plist lives."""
    return _plist_path(tab_watch_label(cfg))


#: How often the macOS update-window tick runs ``ccc update-window`` (tp#3247 B5).
UPDATE_WINDOW_INTERVAL_SEC = 1800


def update_window_label(cfg: config.Config | None = None) -> str:
    """Label for the update-window tick agent (``<prefix>.ccc-update-window``)."""
    base = label(cfg)
    return f"{base.rpartition('.')[0] or base}.ccc-update-window"


def update_window_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the update-window agent's plist lives; its presence is the opt-in."""
    return _plist_path(update_window_label(cfg))


def update_window_drill_label(cfg: config.Config | None = None) -> str:
    """Label of the one-shot night drill agent (``<prefix>.ccc-update-window-drill``)."""
    return f"{update_window_label(cfg)}-drill"


def update_window_drill_plist_path(cfg: config.Config | None = None) -> Path:
    """Where ``ccc update-window-drill -a`` writes the drill agent (``-u`` removes it)."""
    return _plist_path(update_window_drill_label(cfg))


def update_window_drill_plist_content(
    ccc_path: str, agent_label: str, log_path: str, when: tuple[int, int, int, int]
) -> str:
    """The one-shot night drill agent (tp#3247 B12a): ``ccc update-window-drill -r`` once,
    at *when* = ``(month, day, hour, minute)`` local (a ``StartCalendarInterval`` pinned to
    that date; the runner's one-shot claim refuses any other firing). Aqua only, never at
    load, no ``KeepAlive``; ``AI_NO_AUTOCOMMIT`` only (it is no headless ``claude -p``)."""
    month, day, hour, minute = when
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "update-window-drill", "-r"],
            "EnvironmentVariables": _agent_env({"AI_NO_AUTOCOMMIT": "1"}),
            "StartCalendarInterval": {
                "Month": month,
                "Day": day,
                "Hour": hour,
                "Minute": minute,
            },
            "RunAtLoad": False,
            "LimitLoadToSessionType": "Aqua",
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def state_badge(running: bool) -> str:
    """The shared ``✅ (running)`` / ``❌ (not running)`` badge for a process state."""
    return RUNNING_BADGE if running else NOT_RUNNING_BADGE


def _plist_path(agent_label: str | None = None) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{agent_label or label()}.plist"


def _ccc_path() -> str:
    return shutil.which("ccc") or str(Path.home() / ".local" / "bin" / "ccc")


def _path_env() -> str:
    """The explicit PATH launchd agents run with (launchd's own env is minimal)."""
    return ":".join(
        [
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )


def is_installed() -> bool:
    """True if the launchd agent plist is present (daemon auto-close enabled)."""
    return _plist_path().exists()


def is_loaded() -> bool:
    """True if the launchd agent is currently loaded (registered with ``launchctl``).

    Determined live via ``launchctl list <label>`` (exit 0 ⇒ loaded). The daemon is
    a periodic ``StartInterval`` job, so between passes it shows PID ``-`` in
    ``launchctl list`` — it is still loaded and scheduled, i.e. "running" in the
    sense that matters here. Returns False off macOS / when ``launchctl`` is absent.
    """
    if shutil.which("launchctl") is None:
        return False
    result = subprocess.run(
        ["launchctl", "list", label()], capture_output=True, text=True, check=False
    )
    return result.returncode == 0


def _override_env() -> dict[str, str]:
    """``EnvironmentVariables`` entries for any CCC_HOME / CLAUDE_HOME override.

    Without these, a shell whose CCC_HOME/CLAUDE_HOME point elsewhere writes usage
    caches into one tree while the agent housekeeps another — so the daemon would sweep
    orphaned temps (:func:`usage.sweep_stale_temps`) in a directory the producer never
    touches. Empty when neither is set, which is the common single-tree case.
    """
    return {name: value for name in ("CCC_HOME", "CLAUDE_HOME") if (value := os.environ.get(name))}


def _agent_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The ``EnvironmentVariables`` of the install-time agents: *extra*, PATH, HOME and
    any CCC_HOME / CLAUDE_HOME override."""
    return {**(extra or {}), "PATH": _path_env(), "HOME": str(Path.home()), **_override_env()}


def _dump(payload: dict[str, Any]) -> str:
    """Serialise an agent dict with ``plistlib`` — every value XML-escaped (tp#421)."""
    return plistlib.dumps(payload).decode("utf-8")


#: Environment guards of the helper agents: no auto-commit, no recursion into ccc's hooks.
_GUARD_ENV = {"CCC_INTERNAL": "1", "AI_NO_AUTOCOMMIT": "1"}


def plist_content(
    ccc_path: str, interval_sec: int, log_dir: Path, agent_label: str | None = None
) -> str:
    """Return the launchd plist XML for the periodic ``ccc daemon`` agent."""
    return _dump(
        {
            "Label": agent_label or label(),
            "ProgramArguments": [ccc_path, "daemon"],
            "EnvironmentVariables": _agent_env(),
            "StartInterval": interval_sec,
            "RunAtLoad": True,
            "StandardOutPath": str(log_dir / "daemon.log"),
            "StandardErrorPath": str(log_dir / "daemon.err"),
        }
    )


def future_sync_plist_content(
    ccc_path: str, agent_label: str, watch_path: str, log_path: str
) -> str:
    """Return the launchd plist XML for the WatchPaths future-sync agent.

    This agent runs ``ccc sync-future`` whenever anything under *watch_path* changes,
    guarded so it never auto-commits or recurses into ccc's own hooks. Throttled to at
    most one run per 10s. Binary path, label, watch path and log path are resolved by
    :func:`future_sync_plist` at generation time.
    """
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "sync-future"],
            "WatchPaths": [watch_path],
            "ThrottleInterval": 10,
            "RunAtLoad": True,
            "EnvironmentVariables": _agent_env(_GUARD_ENV),
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def future_sync_plist(cfg: config.Config | None = None) -> str:
    """Generate the future-sync WatchPaths agent plist from config.

    Label = :func:`future_sync_label`; watch path = the parent of ``future_dir``
    (the vault's task-files root, so any future/running/done edit triggers a sync);
    log = ``future-sync.log`` under the command-center home. The ``ccc`` binary is
    resolved on PATH at generation time.
    """
    cfg = cfg or config.load_config()
    watch_path = Path(cfg.future_dir).expanduser().parent
    log_path = config.app_home() / "future-sync.log"
    return future_sync_plist_content(
        _ccc_path(), future_sync_label(cfg), str(watch_path), str(log_path)
    )


def quota_probe_plist_content(
    ccc_path: str, agent_label: str, log_path: str, ai_bin: str = ""
) -> str:
    """Return the launchd plist XML for the hourly ``ccc quota -P`` agent.

    ``RunAtLoad`` is false: loading the agent must not spend a request, the first probe
    comes one interval later. *ai_bin* (resolved at generation time) is written into the
    environment as ``AI_BIN`` because launchd's minimal PATH rarely reaches ai.py,
    and without ai.py the probe could only ask config.toml's model, never the registry's.
    """
    ai_env = {"AI_BIN": ai_bin} if ai_bin else {}
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "quota", "-P"],
            "EnvironmentVariables": _agent_env({**_GUARD_ENV, **ai_env}),
            "StartInterval": QUOTA_PROBE_INTERVAL_SEC,
            "RunAtLoad": False,
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def quota_probe_plist(cfg: config.Config | None = None) -> str:
    """Generate the quota-probe agent plist from config (label, log, binaries)."""
    cfg = cfg or config.load_config()
    from . import external_deps  # pylint: disable=import-outside-toplevel  # capability-scoped

    return quota_probe_plist_content(
        _ccc_path(),
        quota_probe_label(cfg),
        str(config.app_home() / "quota-probe.log"),
        external_deps.ai_exe() or "",
    )


def await_poller_plist_content(ccc_path: str, agent_label: str, log_path: str) -> str:
    """Return the launchd plist XML for the 60 s ``ccc await -r`` poller agent.

    ``RunAtLoad`` is false (loading must not probe anything); an idle tick — no active
    await group — returns after one indexed query. Guarded like the other helper agents
    (no auto-commit, no recursion into ccc's hooks). The daemon's 300 s pass is the
    backstop when this agent is missing.
    """
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "await", "-r"],
            "EnvironmentVariables": _agent_env(_GUARD_ENV),
            "StartInterval": AWAIT_POLLER_INTERVAL_SEC,
            "RunAtLoad": False,
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def await_poller_plist(cfg: config.Config | None = None) -> str:
    """Generate the await-poller agent plist from config (label, log, binary)."""
    cfg = cfg or config.load_config()
    return await_poller_plist_content(
        _ccc_path(), await_poller_label(cfg), str(config.app_home() / "await-poller.log")
    )


def await_poller_installed(cfg: config.Config | None = None) -> bool:
    """True if the poller agent's plist is present."""
    return await_poller_plist_path(cfg).exists()


def await_poller_loaded(cfg: config.Config | None = None) -> bool:
    """True if the poller agent is loaded (``launchctl list <label>`` exits 0)."""
    if shutil.which("launchctl") is None:
        return False
    result = subprocess.run(
        ["launchctl", "list", await_poller_label(cfg)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def tab_watch_plist_content(ccc_path: str, agent_label: str, log_path: str) -> str:
    """Return the launchd plist XML for the resident ``ccc tab-symbol --watch`` agent.

    Keeps the badge in front of tab titles renamed in iTerm (see ``tabsymbol.watch``).
    ``KeepAlive`` restarts it if it dies; ``LimitLoadToSessionType Aqua`` — it talks to
    iTerm in the GUI session. Guarded like the other helper agents.
    """
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "tab-symbol", "--watch"],
            "EnvironmentVariables": _agent_env(_GUARD_ENV),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "LimitLoadToSessionType": "Aqua",
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def tab_watch_plist(cfg: config.Config | None = None) -> str:
    """Generate the tab-watch agent plist from config (label, log, binary)."""
    cfg = cfg or config.load_config()
    return tab_watch_plist_content(
        _ccc_path(), tab_watch_label(cfg), str(config.app_home() / "tab-watch.log")
    )


def _write_and_load(path: Path, content: str) -> subprocess.CompletedProcess[str]:
    """Write *path* and (re)load it with ``launchctl``; the ``load`` result."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["launchctl", "unload", str(path)], capture_output=True, check=False)
    return subprocess.run(
        ["launchctl", "load", str(path)], capture_output=True, text=True, check=False
    )


def is_external(agent_label: str, cfg: config.Config | None = None) -> bool:
    """True when *agent_label* is in ``launchd_external_labels`` (another manager owns it).

    ccc then never writes, loads, unloads or removes that agent's plist."""
    owned = (cfg or config.load_config()).launchd_external_labels
    return isinstance(owned, list) and agent_label in owned


def _skip_external(agent_label: str, cfg: config.Config) -> bool:
    """Print the skip notice and return True when *agent_label* is externally owned."""
    if not is_external(agent_label, cfg):
        return False
    print(f"skipped launchd agent {agent_label}: listed in launchd_external_labels")
    return True


def install() -> int:
    cfg = config.load_config()
    app = config.app_home()
    app.mkdir(parents=True, exist_ok=True)
    path = _plist_path(label(cfg))
    if not _skip_external(label(cfg), cfg):
        result = _write_and_load(path, plist_content(_ccc_path(), cfg.daemon_interval_sec, app))
        if result.returncode == 0:
            print(f"installed and loaded launchd agent: {path}")
            print(f"  runs `ccc daemon` every {cfg.daemon_interval_sec}s; logs in {app}")
        else:
            print(f"wrote {path} but `launchctl load` failed:\n{result.stderr.strip()}")
            return 1
    probe_path = quota_probe_plist_path(cfg)
    if not _skip_external(quota_probe_label(cfg), cfg):
        result = _write_and_load(probe_path, quota_probe_plist(cfg))
        if result.returncode != 0:
            print(f"wrote {probe_path} but `launchctl load` failed:\n{result.stderr.strip()}")
            return 1
        print(f"installed and loaded launchd agent: {probe_path}")
        print(f"  runs `ccc quota -P` every {QUOTA_PROBE_INTERVAL_SEC}s (not at load)")
    poller_path = await_poller_plist_path(cfg)
    if not _skip_external(await_poller_label(cfg), cfg):
        result = _write_and_load(poller_path, await_poller_plist(cfg))
        if result.returncode != 0:
            print(f"wrote {poller_path} but `launchctl load` failed:\n{result.stderr.strip()}")
            print("  `ccc await` still works: the daemon's pass probes as a slower backstop")
            return 1
        print(f"installed and loaded launchd agent: {poller_path}")
        print(f"  runs `ccc await -r` every {AWAIT_POLLER_INTERVAL_SEC}s (idle unless armed)")
    sync_path = future_sync_plist_path(cfg)
    if not _skip_external(future_sync_label(cfg), cfg):
        result = _write_and_load(sync_path, future_sync_plist(cfg))
        if result.returncode != 0:
            print(f"wrote {sync_path} but `launchctl load` failed:\n{result.stderr.strip()}")
            return 1
        print(f"installed and loaded launchd agent: {sync_path}")
        print("  runs `ccc sync-future` whenever the vault's task files change")
    watch_path = tab_watch_plist_path(cfg)
    if not _skip_external(tab_watch_label(cfg), cfg):
        result = _write_and_load(watch_path, tab_watch_plist(cfg))
        if result.returncode != 0:
            print(f"wrote {watch_path} but `launchctl load` failed:\n{result.stderr.strip()}")
            return 1
        print(f"installed and loaded launchd agent: {watch_path}")
        print("  runs `ccc tab-symbol --watch` (keeps the badge on renamed iTerm tabs)")
    return 0


def plists(cfg: config.Config | None = None) -> dict[str, str]:
    """Every agent :func:`install` writes, as ``{label: plist XML}`` (nothing is written)."""
    cfg = cfg or config.load_config()
    return {
        label(cfg): plist_content(
            _ccc_path(), cfg.daemon_interval_sec, config.app_home(), label(cfg)
        ),
        await_poller_label(cfg): await_poller_plist(cfg),
        quota_probe_label(cfg): quota_probe_plist(cfg),
        future_sync_label(cfg): future_sync_plist(cfg),
        tab_watch_label(cfg): tab_watch_plist(cfg),
    }


def print_plist(agent_label: str) -> int:
    """Print the plist :func:`install` would write for *agent_label*; 2 for an unknown label.

    Side-effect free (no file write, no ``launchctl``): regular-tasks.py's restore and
    drift check render ccc's agents through this (tp#769)."""
    rendered = plists()
    if agent_label not in rendered:
        print(
            f"unknown ccc launchd label {agent_label!r}; known: {', '.join(sorted(rendered))}",
            file=sys.stderr,
        )
        return 2
    sys.stdout.write(rendered[agent_label])
    return 0


def uninstall() -> int:
    cfg = config.load_config()
    removed = False
    for agent_label in (
        label(cfg),
        quota_probe_label(cfg),
        await_poller_label(cfg),
        future_sync_label(cfg),
        tab_watch_label(cfg),
    ):
        path = _plist_path(agent_label)
        if _skip_external(agent_label, cfg):
            continue
        if path.exists():
            subprocess.run(["launchctl", "unload", str(path)], capture_output=True, check=False)
            path.unlink()
            print(f"unloaded and removed {path}")
            removed = True
    if not removed:
        print("launchd agent not installed")
    return 0


# --------------------------------------------------------------------------- #
# macOS update-window tick (tp#3247 B5) — opt-in, its own agent, never part of install()
# --------------------------------------------------------------------------- #
def update_window_plist_content(
    ccc_path: str, agent_label: str, log_path: str, opening: tuple[int, int] | None = None
) -> str:
    """The update-window tick agent: ``ccc update-window`` every 30 min, at login and at the
    window's opening (*opening* = ``(hour, minute)``, a ``StartCalendarInterval``; tp#3247
    B5d — the 30-min interval alone may first fire up to 30 min into the window).

    ``RunAtLoad`` is what brings parked sessions back after the restart (the agent loads at
    the first login); ``LimitLoadToSessionType Aqua`` — the park and the resume talk to
    iTerm. Only ``AI_NO_AUTOCOMMIT`` is set: ``CCC_INTERNAL`` would mark the tick as a
    headless ``claude -p`` run, and it is not one. Its JSON decisions go to
    ``update-window.log`` (written by the verb); stdout/stderr to *log_path*.
    """
    return _dump(
        {
            "Label": agent_label,
            "ProgramArguments": [ccc_path, "update-window"],
            "EnvironmentVariables": _agent_env({"AI_NO_AUTOCOMMIT": "1"}),
            "StartInterval": UPDATE_WINDOW_INTERVAL_SEC,
            **(
                {"StartCalendarInterval": {"Hour": opening[0], "Minute": opening[1]}}
                if opening is not None
                else {}
            ),
            "RunAtLoad": True,
            "LimitLoadToSessionType": "Aqua",
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
        }
    )


def update_window_plist(cfg: config.Config | None = None) -> str:
    """Generate the update-window agent plist from config (label, log, binary)."""
    from . import update_window

    cfg = cfg or config.load_config()
    try:
        start = update_window.parse_window(str(cfg.update_window or "01:00-06:00")).start
        opening: tuple[int, int] | None = (start.hour, start.minute)
    except ValueError:
        opening = None  # an invalid window: the tick itself logs the error
    return update_window_plist_content(
        _ccc_path(),
        update_window_label(cfg),
        str(config.app_home() / "update-window.out"),
        opening,
    )


def update_window_install(
    cfg: config.Config | None = None, *, dry_run: bool = False, remove: bool = False
) -> int:
    """``ccc install-update-window``: write the plist (``-n`` prints it; ``-u`` removes it).

    Installing only writes the file — loading it is ``launchctl bootstrap`` (the user's
    step). ``-u`` boots the agent out (when loaded) and removes the plist.
    """
    cfg = cfg or config.load_config()
    path = update_window_plist_path(cfg)
    agent = update_window_label(cfg)
    if is_external(agent, cfg) and not (dry_run and not remove):
        print(
            f"refusing: {agent} is listed in launchd_external_labels (another manager owns it)",
            file=sys.stderr,
        )
        return 2
    if remove:
        if dry_run:
            print(f"would boot out {_gui_domain()}/{agent} and remove {path}")
            return 0
        if shutil.which("launchctl") is not None:
            result = _launchctl("print", f"{_gui_domain()}/{agent}")
            if result.returncode == 0:
                out = _launchctl("bootout", f"{_gui_domain()}/{agent}")
                if out.returncode != 0:
                    print(f"launchctl bootout failed:\n{out.stderr.strip()}", file=sys.stderr)
                    return 1
                print(f"booted out {agent}")
        if path.exists():
            path.unlink()
            print(f"removed {path}")
        else:
            print("update-window agent not installed")
        return 0
    content = update_window_plist(cfg)
    if dry_run:
        sys.stdout.write(content)
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    print(f"wrote {path}")
    print(f"load it: launchctl bootstrap {_gui_domain()} {path}")
    return 0


# --------------------------------------------------------------------------- #
# Resident panel server (tp#70) — opt-in, its own agent, never part of install()
# --------------------------------------------------------------------------- #
def panel_server_label(cfg: config.Config | None = None) -> str:
    """Label for the resident panel-server agent (``<launchd_label>-panel-server``)."""
    return f"{label(cfg)}-panel-server"


def panel_server_plist_path(cfg: config.Config | None = None) -> Path:
    """Where the panel-server plist lives; its presence IS the opt-in (no config key)."""
    return _plist_path(panel_server_label(cfg))


def panel_server_plist_content(
    ccc_path: str, agent_label: str, app_home: Path, env: dict[str, str] | None = None
) -> str:
    """The panel-server agent plist (``plistlib`` — every value XML-escaped).

    ``KeepAlive = {SuccessfulExit: false}``: a crash or watchdog ``exit 1`` is restarted,
    a clean exit (SIGTERM, "already running") is not. ``LimitLoadToSessionType Aqua`` —
    it needs the window server; ``ProcessType Interactive`` — no background throttling.
    """
    environment = {"PATH": _path_env(), "HOME": str(Path.home()), **(env or {})}
    payload = {
        "Label": agent_label,
        "ProgramArguments": [ccc_path, "panel-server"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "EnvironmentVariables": environment,
        "StandardOutPath": str(app_home / "panel-server.log"),
        "StandardErrorPath": str(app_home / "panel-server.err"),
    }
    return _dump(payload)


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def panel_server_loaded(cfg: config.Config | None = None) -> bool:
    """True when launchd knows the panel-server agent (``launchctl print`` exit 0)."""
    if shutil.which("launchctl") is None:
        return False
    return _launchctl("print", f"{_gui_domain()}/{panel_server_label(cfg)}").returncode == 0


def panel_server_start(cfg: config.Config | None = None) -> int:
    """``launchctl bootstrap`` the installed agent (no-op message when not installed)."""
    path = panel_server_plist_path(cfg)
    if not path.exists():
        print("panel server not installed — ccc panel-server --install")
        return 1
    if panel_server_loaded(cfg):
        print(f"panel server already loaded ({panel_server_label(cfg)})")
        return 0
    result = _launchctl("bootstrap", _gui_domain(), str(path))
    if result.returncode != 0:
        print(f"launchctl bootstrap failed:\n{result.stderr.strip()}")
        return 1
    print(f"started {panel_server_label(cfg)}")
    return 0


def panel_server_stop(cfg: config.Config | None = None) -> int:
    """``launchctl bootout`` the agent (KeepAlive cannot bring it back until --start)."""
    if not panel_server_loaded(cfg):
        print("panel server not loaded")
        return 0
    result = _launchctl("bootout", f"{_gui_domain()}/{panel_server_label(cfg)}")
    if result.returncode != 0:
        print(f"launchctl bootout failed:\n{result.stderr.strip()}")
        return 1
    print(f"stopped {panel_server_label(cfg)}")
    return 0


def panel_server_install(cfg: config.Config | None = None) -> int:
    """Opt in: write the plist, install the chord poker, bootstrap the agent.

    The poker (``<app_home>/panel-poke.sh``) is what Karabiner's q+p / s+p rules run
    once rewired; it falls back to today's cold command by itself whenever the server is
    not ``ready``/``busy``. Run from the user's own shell: the server's first iTerm probe
    may raise the one-time Automation (TCC) prompt for its executable.
    """
    from . import panelpoke  # pylint: disable=import-outside-toplevel

    cfg = cfg or config.load_config()
    app = config.app_home()
    app.mkdir(parents=True, exist_ok=True)
    env = _override_env()
    poker = panelpoke.install_poker(app, _ccc_path(), env)
    print(f"installed chord poker: {poker}")
    path = panel_server_plist_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        panel_server_plist_content(_ccc_path(), panel_server_label(cfg), app, env),
        encoding="utf-8",
    )
    print(f"wrote {path}")
    if panel_server_loaded(cfg):
        _launchctl("bootout", f"{_gui_domain()}/{panel_server_label(cfg)}")
    rc = panel_server_start(cfg)
    if rc == 0:
        print("rewire the Karabiner q+p / s+p rules to the poker (see docs/reference.md)")
    return rc


def panel_server_uninstall(cfg: config.Config | None = None, *, purge: bool = False) -> int:
    """Boot out and remove the plist; keep the poker (Karabiner may still run it) unless *purge*."""
    from . import panelpoke  # pylint: disable=import-outside-toplevel

    cfg = cfg or config.load_config()
    panel_server_stop(cfg)
    path = panel_server_plist_path(cfg)
    if path.exists():
        path.unlink()
        print(f"removed {path}")
    else:
        print("panel server agent not installed")
    if purge and panelpoke.remove_poker(config.app_home()):
        print(f"removed {panelpoke.poker_path(config.app_home())}")
    return 0
