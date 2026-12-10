#!/usr/bin/env python3
"""``ccc reboot-park`` — park every live interactive Claude session before a macOS update restart.

tp#3247 B3. One run (a *generation*) does, in this order:

1. **Manifest first.** ``ccc snapshot`` is taken, then
   ``$CCC_HOME/command-center/reboot-park/<generation>.json`` (dir ``0700``, file ``0600``,
   ``mkstemp`` + ``fsync`` + ``os.replace``) is written with the boot id
   (``kern.boottime``), the generation, the tp hold token (when given), the snapshot name and
   the full inventory of live interactive Claude sessions (UUID, account ``config_dir``,
   ``no_codex``, cwd, iTerm tab/pane, pid, tty) — BEFORE anything is typed anywhere.
   Headless (``sdk-cli``), background and account-conflicted sessions are not inventoried.
2. **Per session**, through the recorded states ``asked`` → ``handoff_valid`` →
   ``close_intent`` → ``exited`` → ``pane_closed``, each written durably before the next
   side effect:

   * ``asked``: the park prompt went through ``ccc send``'s path
     (:func:`bridge_send.run_send`) with the strict input-box guard — only a provably empty
     box is typed into; a draft, an unreadable box, the user typing, a busy lock … leave the
     entry pending and the next pass retries it.
   * ``handoff_valid``: ``<manifest dir>/<generation>/<sid>.md`` exists, is non-empty and
     names the generation.
   * ``close_intent``: the session is idle with nobody typing into its tab; the transcript
     size is recorded. Immediately before the SIGTERM the target is revalidated (same UUID,
     registry pid, tty, foreground job, idle, transcript not grown since): any mismatch
     leaves it running as ``hard`` with the reason.
   * ``exited`` once the pid is gone; ``pane_closed`` once the exact iTerm pane is closed
     (:func:`terminal.close_iterm_session`, so split siblings survive).

3. **Deadline** (``-d``, default 20 min): every entry still before ``exited`` becomes
   ``hard`` (left running, resumable from its transcript); an ``exited`` entry whose pane
   would not close stays ``exited`` with the reason.

``-g ID`` naming an existing manifest of THIS boot continues it from its recorded states (no
new snapshot, no new inventory) — the recovery path after an interrupted run.
``ccc reboot-resume`` (tp#3247 B4) consumes the manifest.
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
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bridge_json import BridgeError

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps
    from .models import LiveSession

#: Manifest schema version.
VERSION = 1
#: Default busy-session deadline in minutes (the plan's settled default).
DEFAULT_DEADLINE_MIN = 20
#: Seconds between two passes over the pending entries.
PASS_SEC = 10.0
#: Seconds one pass waits for a SIGTERMed pid to go away before moving on.
EXIT_WAIT_SEC = 10.0
DIR_MODE = 0o700
FILE_MODE = 0o600

ST_INVENTORIED = "inventoried"
ST_ASKED = "asked"
ST_HANDOFF_VALID = "handoff_valid"
ST_CLOSE_INTENT = "close_intent"
ST_EXITED = "exited"
ST_PANE_CLOSED = "pane_closed"
ST_HARD = "hard"
#: States no further pass changes.
FINAL_STATES = frozenset({ST_PANE_CLOSED, ST_HARD})
#: States whose session is still running (the deadline turns them ``hard``).
RUNNING_STATES = frozenset({ST_INVENTORIED, ST_ASKED, ST_HANDOFF_VALID, ST_CLOSE_INTENT})

#: A send that typed something but could not be correlated still counts as asked.
_TYPED_CODES = frozenset({"delivery_unknown"})
#: Refusals that mean the session is gone or not ours any more: ``hard`` at once.
_GONE_CODES = frozenset({"not_running", "background", "account_conflict"})

_GEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# --------------------------------------------------------------------------- #
# Seams
# --------------------------------------------------------------------------- #
def _default_bridge() -> BridgeDeps:
    from . import bridge_target

    return bridge_target.default_deps()


def _default_snapshot() -> str:
    """Take a ``ccc snapshot``; its file name (raises ``RuntimeError`` on failure)."""
    from . import snapshot

    return snapshot.write_snapshot(snapshot._capture()).name  # pylint: disable=protected-access


def _default_send(bridge: BridgeDeps, session_id: str, text: str) -> dict[str, Any]:
    from . import bridge_send

    return bridge_send.run_send(bridge, session_id, text, strict_input=True)


def _default_close_pane(iterm_session_id: str) -> str:
    from . import terminal

    return terminal.close_iterm_session(iterm_session_id)


def _default_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _default_root() -> Path:
    from . import config

    return config.app_home() / "reboot-park"


def _default_no_codex(session_id: str) -> bool:
    from .store import Store

    with Store() as store:
        row = store.get(session_id)
    return bool(row is not None and row.no_codex)


def parse_boottime(text: str) -> str:
    """``kern.boottime`` (``{ sec = 1765000000, usec = 12345 } …``) → ``"1765000000.12345"``."""
    match = re.search(r"sec\s*=\s*(\d+)\s*,\s*usec\s*=\s*(\d+)", text)
    return f"{match.group(1)}.{match.group(2)}" if match else ""


def boot_id() -> str:
    """This boot's identity: ``kern.boottime`` on macOS, ``/proc``'s boot id on Linux."""
    exe = "/usr/sbin/sysctl" if os.path.exists("/usr/sbin/sysctl") else "sysctl"
    try:
        out = subprocess.run(
            [exe, "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    found = parse_boottime(out or "")
    if found:
        return found
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@dataclass
class ParkDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc reboot-park`` (replaced wholesale in tests)."""

    bridge: Callable[[], BridgeDeps] = _default_bridge
    snapshot: Callable[[], str] = _default_snapshot
    send: Callable[[BridgeDeps, str, str], dict[str, Any]] = _default_send
    close_pane: Callable[[str], str] = _default_close_pane
    kill: Callable[[int, int], None] = os.kill
    pid_alive: Callable[[int], bool] = _default_pid_alive
    boot_id: Callable[[], str] = boot_id
    root: Callable[[], Path] = _default_root
    no_codex: Callable[[str], bool] = _default_no_codex
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    extra: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #
def new_generation(now: datetime) -> str:
    """A fresh generation id: ``<UTC stamp>-<6 hex>``."""
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def manifest_path(root: Path, generation: str) -> Path:
    return root / f"{generation}.json"


def handoff_path(root: Path, generation: str, session_id: str) -> Path:
    return root / generation / f"{session_id}.md"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    os.chmod(path, DIR_MODE)


def write_manifest(path: Path, data: dict[str, Any]) -> None:
    """Atomically and durably write *data* (``0600``; ``mkstemp`` + ``fsync`` + ``os.replace``)."""
    _ensure_dir(path.parent)
    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ValueError(f"{path}: not a reboot-park manifest (version {VERSION})")
    return data


@contextmanager
def park_lock(root: Path) -> Iterator[None]:
    """One parker at a time (``flock`` on ``<root>/.lock``; refuses when held)."""
    _ensure_dir(root)
    fd = os.open(str(root / ".lock"), os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another `ccc reboot-park` is running") from exc
        yield
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- #
# Inventory
# --------------------------------------------------------------------------- #
def parkable(live: LiveSession) -> bool:
    """A live interactive Claude session a person runs in a tab (headless/background: no)."""
    return (
        bool(live.alive)
        and live.kind == "interactive"
        and live.entrypoint == "cli"
        and live.agent == "claude"
        and not live.conflict
        and bool(live.config_dir)
    )


def _tab_parts(iterm_session_id: str) -> tuple[str, str]:
    """``("w0t1", "<UUID>")`` from ``w0t1p0:<UUID>``; ``("", UUID)`` for a bare UUID."""
    from . import tab_titles

    head = iterm_session_id.split(":", 1)[0] if ":" in iterm_session_id else ""
    tab = head.rsplit("p", 1)[0] if "p" in head else head
    return tab, tab_titles.uuid_of(iterm_session_id)


def inventory(deps: ParkDeps, bridge: BridgeDeps, only: Sequence[str] = ()) -> list[dict[str, Any]]:
    """One entry per parkable live session (``only`` restricts by session id)."""
    from . import bridge_target, terminal

    wanted = set(only)
    table = bridge.ps_table()
    entries: list[dict[str, Any]] = []
    for live in sorted(bridge.discover(), key=lambda s: s.session_id):
        if not parkable(live) or (wanted and live.session_id not in wanted):
            continue
        try:
            tab_id = bridge_target.tab_for(bridge, live)
        except BridgeError as exc:
            tab_id, note = "", exc.code
        else:
            note = ""
        tab, pane = _tab_parts(tab_id)
        entries.append(
            {
                "session_id": live.session_id,
                "config_dir": live.config_dir,
                "no_codex": deps.no_codex(live.session_id),
                "cwd": live.cwd,
                "iterm_session_id": tab_id,
                "tab": tab,
                "pane": pane,
                "pid": live.pid,
                "tty": terminal.pid_tty(live.pid, table) or "",
                "raw_status": live.raw_status,
                "state": ST_INVENTORIED,
                "reason": note,
                "attempts": 0,
                "history": [],
            }
        )
    return entries


def park_prompt(generation: str, path: Path) -> str:
    """The text typed into each session (no control characters, well under 4000 chars)."""
    return (
        f"[ccc reboot-park {generation}] A macOS update restart is coming; ccc is parking "
        "every session and resumes this one (same session id) after the restart.\n"
        "1. Start no new work. Stop or wait for your subagents and background tasks.\n"
        f"2. Write your handoff (park-relay format: ## Status, ## Done, ## Next, "
        f"## Worktree, ## Questions) to {path} — its first line must name the generation "
        f"`{generation}`.\n"
        "3. Then end your turn. ccc closes this tab once the handoff is there."
    )


def handoff_ok(path: Path, generation: str) -> bool:
    """The handoff exists, is non-empty and names the generation."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(text.strip()) and generation in text


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #
class Parker:
    """Drives one manifest's entries; every state change is saved before the next action."""

    def __init__(self, deps: ParkDeps, bridge: BridgeDeps, path: Path, data: dict[str, Any]):
        self.deps = deps
        self.bridge = bridge
        self.path = path
        self.data = data
        self.root = path.parent

    # -- persistence ------------------------------------------------------- #
    def _stamp(self) -> str:
        return self.deps.now().isoformat(timespec="seconds")

    def save(self) -> None:
        self.data["updated_at"] = self._stamp()
        write_manifest(self.path, self.data)

    def set_state(self, entry: dict[str, Any], state: str, reason: str = "", **extra: Any) -> None:
        entry["state"] = state
        entry["reason"] = reason
        entry.update(extra)
        entry.setdefault("history", []).append(
            {"state": state, "at": self._stamp(), "reason": reason}
        )
        self.save()

    def note(self, entry: dict[str, Any], reason: str) -> None:
        """Record why the entry did not move this pass (durable, state unchanged)."""
        if entry.get("reason") != reason:
            entry["reason"] = reason
            self.save()

    # -- helpers ----------------------------------------------------------- #
    def handoff(self, entry: dict[str, Any]) -> Path:
        return handoff_path(self.root, str(self.data["generation"]), str(entry["session_id"]))

    def _transcript_size(self, entry: dict[str, Any]) -> int | None:
        path = self.bridge.transcript(
            str(entry["cwd"]), str(entry["session_id"]), str(entry["config_dir"])
        )
        if path is None:
            return None
        try:
            return path.stat().st_size
        except OSError:
            return None

    def _target(self, entry: dict[str, Any]) -> Any:
        """Fresh revalidation of the inventoried identity (raises :class:`BridgeError`)."""
        from . import bridge_target

        sid = str(entry["session_id"])
        target = bridge_target.revalidate(self.bridge, sid, str(entry["iterm_session_id"]))
        if target.live.pid != entry["pid"]:
            raise BridgeError("pid_changed", f"registry pid {target.live.pid} != {entry['pid']}")
        if entry.get("tty") and target.tty != entry["tty"]:
            raise BridgeError("tty_changed", f"tty {target.tty} != {entry['tty']}")
        if target.live.config_dir != entry["config_dir"]:
            raise BridgeError("account_changed", "the session's account changed")
        return target

    # -- steps ------------------------------------------------------------- #
    def step(self, entry: dict[str, Any]) -> None:
        """Advance *entry* as far as it can go in this pass."""
        state = entry["state"]
        if state == ST_INVENTORIED:
            self._ask(entry)
        if entry["state"] == ST_ASKED:
            self._check_handoff(entry)
        if entry["state"] == ST_HANDOFF_VALID:
            self._intend_close(entry)
        if entry["state"] == ST_CLOSE_INTENT:
            self._terminate(entry)
        if entry["state"] == ST_EXITED:
            self._close_pane(entry)

    def _ask(self, entry: dict[str, Any]) -> None:
        if not entry.get("iterm_session_id"):
            self.note(entry, "no_tab")
            return
        if handoff_ok(self.handoff(entry), str(self.data["generation"])):
            # Asked by an interrupted run that did not get to record it.
            self.set_state(entry, ST_ASKED, "handoff_already_written")
            return
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        self.save()
        text = park_prompt(str(self.data["generation"]), self.handoff(entry))
        try:
            data = self.deps.send(self.bridge, str(entry["session_id"]), text)
        except BridgeError as exc:
            if exc.code in _TYPED_CODES:
                self.set_state(entry, ST_ASKED, exc.code)
            elif exc.code in _GONE_CODES:
                self.set_state(entry, ST_HARD, f"{exc.code} before the park prompt")
            else:
                self.note(entry, exc.code)
            return
        self.set_state(entry, ST_ASKED, "", delivery_id=data.get("delivery_id"))

    def _check_handoff(self, entry: dict[str, Any]) -> None:
        if handoff_ok(self.handoff(entry), str(self.data["generation"])):
            self.set_state(entry, ST_HANDOFF_VALID, "", handoff=str(self.handoff(entry)))
        else:
            self.note(entry, "waiting_for_handoff")

    def _intend_close(self, entry: dict[str, Any]) -> None:
        from . import bridge_target

        try:
            target = self._target(entry)
            if target.status != "idle":
                self.note(entry, f"not_idle:{target.raw_status}")
                return
            bridge_target.guard_user_active(self.bridge, str(entry["iterm_session_id"]))
        except BridgeError as exc:
            if exc.code in _GONE_CODES:
                self.set_state(entry, ST_HARD, f"{exc.code} after the handoff")
            else:
                self.note(entry, exc.code)
            return
        size = self._transcript_size(entry)
        if size is None:
            self.note(entry, "transcript_unreadable")
            return
        self.set_state(entry, ST_CLOSE_INTENT, "", transcript_size=size)

    def _terminate(self, entry: dict[str, Any]) -> None:
        pid = int(entry["pid"])
        if not self.deps.pid_alive(pid):
            self.set_state(entry, ST_EXITED, "")
            return
        # Immediately before the SIGTERM: the same session, pid, tty, idle, no new turn.
        try:
            target = self._target(entry)
        except BridgeError as exc:
            self.set_state(entry, ST_HARD, f"revalidation: {exc.code}")
            return
        if target.status != "idle":
            self.set_state(entry, ST_HARD, f"revalidation: not idle ({target.raw_status})")
            return
        size = self._transcript_size(entry)
        if size != entry.get("transcript_size"):
            self.set_state(entry, ST_HARD, "revalidation: transcript grew after the handoff")
            return
        try:
            self.deps.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            self.set_state(entry, ST_HARD, "SIGTERM not permitted")
            return
        waited = self.deps.monotonic() + EXIT_WAIT_SEC
        while self.deps.pid_alive(pid) and self.deps.monotonic() < waited:
            self.deps.sleep(0.5)
        if self.deps.pid_alive(pid):
            self.note(entry, "sigterm_sent_still_running")
            return
        self.set_state(entry, ST_EXITED, "")

    def _close_pane(self, entry: dict[str, Any]) -> None:
        closed = self.deps.close_pane(str(entry["iterm_session_id"]))
        if closed:
            self.set_state(entry, ST_PANE_CLOSED, "", closed=closed)
        else:
            self.note(entry, "pane_close_failed")

    # -- the run ----------------------------------------------------------- #
    def pending(self) -> list[dict[str, Any]]:
        return [e for e in self.data["entries"] if e["state"] not in FINAL_STATES]

    def expire(self) -> None:
        """Past the deadline: every still-running entry is ``hard`` (left running)."""
        for entry in self.data["entries"]:
            if entry["state"] in RUNNING_STATES:
                last = entry.get("reason") or entry["state"]
                self.set_state(entry, ST_HARD, f"deadline ({entry['state']}: {last})")

    def run(self, deadline_mono: float) -> None:
        while True:
            for entry in self.pending():
                self.step(entry)
            if not self.pending() or not any(e["state"] in RUNNING_STATES for e in self.pending()):
                # Only ``exited`` entries whose pane would not close may be left: one more
                # try each, then they stay ``exited``.
                break
            if self.deps.monotonic() >= deadline_mono:
                self.expire()
                break
            self.deps.sleep(PASS_SEC)
        for entry in self.pending():
            if entry["state"] == ST_EXITED:
                self._close_pane(entry)
        self.data["phase"] = "parked"
        self.save()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def summary(data: dict[str, Any], path: Path | None) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for entry in data.get("entries", []):
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    return {
        "generation": data.get("generation"),
        "manifest": str(path) if path else None,
        "phase": data.get("phase"),
        "boot_id": data.get("boot_id"),
        "snapshot": data.get("snapshot"),
        "counts": counts,
        "entries": [
            {k: e.get(k) for k in ("session_id", "state", "reason", "pane", "pid", "tty")}
            for e in data.get("entries", [])
        ],
    }


def _print(result: dict[str, Any], as_json: bool, out: Any) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
        return
    head = "dry run — " if result.get("dry_run") else ""
    print(
        f"{head}reboot-park {result['generation']}: {result['counts'] or 'no sessions'}", file=out
    )
    if result.get("manifest"):
        print(f"manifest: {result['manifest']}", file=out)
    for e in result["entries"]:
        why = f" ({e['reason']})" if e.get("reason") else ""
        print(f"  {e['session_id']}  {e['state']}{why}", file=out)


def park(  # pylint: disable=too-many-arguments
    deps: ParkDeps,
    *,
    generation: str | None = None,
    deadline_min: float = DEFAULT_DEADLINE_MIN,
    only: Sequence[str] = (),
    hold_token: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run (or continue) one park generation; the summary (raises ``RuntimeError``)."""
    if generation is not None and not _GEN_RE.match(generation):
        raise RuntimeError(f"invalid generation id {generation!r}")
    if deadline_min <= 0:
        raise RuntimeError("the deadline must be positive")
    bridge = deps.bridge()
    root = deps.root()
    started = deps.monotonic()
    now = deps.now()
    gen = generation or new_generation(now)
    path = manifest_path(root, gen)
    if dry_run:
        data: dict[str, Any] = {
            "generation": gen,
            "phase": "dry_run",
            "boot_id": deps.boot_id(),
            "snapshot": None,
        }
        data["entries"] = (
            load_manifest(path)["entries"] if path.exists() else inventory(deps, bridge, only)
        )
        result = summary(data, None)
        result["dry_run"] = True
        return result
    with park_lock(root):
        boot = deps.boot_id()
        if not boot:
            raise RuntimeError("cannot read the boot id (kern.boottime) — nothing parked")
        if path.exists():
            data = load_manifest(path)
            if data.get("boot_id") != boot:
                raise RuntimeError(
                    f"manifest {gen} belongs to another boot — `ccc reboot-resume` owns it"
                )
            deadline_mono = started + max(
                0.0,
                (datetime.fromisoformat(str(data["deadline_at"])) - now).total_seconds(),
            )
        else:
            try:
                snap = deps.snapshot()
                snap_error = ""
            except (RuntimeError, OSError) as exc:
                snap, snap_error = "", str(exc)
            data = {
                "version": VERSION,
                "generation": gen,
                "boot_id": boot,
                "created_at": now.isoformat(timespec="seconds"),
                "deadline_min": deadline_min,
                "deadline_at": (now + timedelta(minutes=deadline_min)).isoformat(
                    timespec="seconds"
                ),
                "hold_token": hold_token,
                "snapshot": snap or None,
                "snapshot_error": snap_error or None,
                "handoff_dir": str(root / gen),
                "phase": "parking",
                "entries": inventory(deps, bridge, only),
            }
            write_manifest(path, data)  # the full inventory is durable BEFORE any send
            deadline_mono = started + deadline_min * 60
        _ensure_dir(root / gen)
        Parker(deps, bridge, path, data).run(deadline_mono)
    return summary(data, path)


def run(args: argparse.Namespace, deps: ParkDeps | None = None) -> int:
    """``ccc reboot-park`` entry point."""
    try:
        result = park(
            deps or ParkDeps(),
            generation=args.generation,
            deadline_min=args.deadline,
            only=args.only or (),
            hold_token=args.hold_token,
            dry_run=args.dry_run,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print(result, args.json, sys.stdout)
    return 0
