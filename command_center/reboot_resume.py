#!/usr/bin/env python3
"""``ccc reboot-resume`` — bring back the sessions ``ccc reboot-park`` parked.

tp#3247 B4. One run takes the recovery lock (``<root>/.resume.lock``) and walks every
manifest under ``$CCC_HOME/command-center/reboot-park/`` that is not ``done`` (``-m PATH``:
just that one). Two modes per manifest:

* **post-reboot** — the boot id differs from the manifest's (or ``-f``). First the iTerm
  launch path is proven with :func:`terminal.probe_launch` (``ccc terminal-probe``'s ladder,
  one marker tab), retried for at most :data:`PROBE_WAIT_SEC`; not ready → exit
  :data:`EXIT_NOT_READY`, nothing touched, the next tick retries. Then EVERY entry is
  brought back.
* **same boot** — no restart happened (B5 calls it after the window). Only a manifest whose
  park finished (``phase = parked``) is touched; only entries the park closed
  (``pane_closed``, and ``exited`` — killed, pane left open) are reopened; ``hard`` entries
  are left alone (``left_running``). The prompt says the restart did not happen.

Per entry (``entry["resume"]``), each state written durably before the next side effect:

* ``live_found`` — the UUID is live in the registry already (macOS window restoration, the
  user, an earlier run): never reopened, only prompted if the prompt is still owed.
* ``open_intent`` → ``tab_opened`` — reopened through ``ccc resume-job``'s path (its live
  check and account-pinned launcher, :func:`cli._resume_job`) after
  :func:`core.resume_blockers`, a disabled-seat check and an account-drift check on the
  manifest's ``config_dir``. ``open_intent`` is saved BEFORE the launch, so a crash at any
  point after it never opens a second tab: the run waits for the session to appear and
  only blocks it after :data:`OPEN_GRACE_MIN`.
* ``prompt_delivered`` — the resume prompt went through ``ccc send``'s path
  (:func:`bridge_send.run_send`, strict input box: only a provably empty box is typed into).
* ``blocked:<reason>`` / ``left_running`` — resolved without a prompt.

When every entry is resolved: the tp dispatcher hold is released with the manifest's token
(``tp dispatch hold -x -t``; a refusal — e.g. the hold already expired — is recorded, not
retried), ONE push notification carries the resumed / hard / blocked counts and the manifest
is marked ``done``. Unresolved entries stay for the next tick.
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
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import reboot_park as rp
from .bridge_json import BridgeError

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps

#: Exit status when iTerm cannot open a tab yet (EX_TEMPFAIL: the next tick retries).
EXIT_NOT_READY = 75
#: How long the iTerm probe is retried before giving up for this tick.
PROBE_WAIT_SEC = 300.0
PROBE_RETRY_SEC = 30.0
#: How long one run keeps passing over unresolved entries before leaving them to the next tick.
RUN_SEC = 300.0
PASS_SEC = 10.0
#: A reopened session that has not shown up live after this long is blocked.
OPEN_GRACE_MIN = 15
#: Launch attempts that opened nothing before an entry is blocked.
MAX_OPEN_ATTEMPTS = 3

RS_PENDING = "pending"
RS_LIVE_FOUND = "live_found"
RS_OPEN_INTENT = "open_intent"
RS_TAB_OPENED = "tab_opened"
RS_PROMPT_DELIVERED = "prompt_delivered"
RS_LEFT_RUNNING = "left_running"
RS_BLOCKED = "blocked"
#: Resume states no further pass changes.
RESOLVED = frozenset({RS_PROMPT_DELIVERED, RS_LEFT_RUNNING, RS_BLOCKED})

MODE_POST_REBOOT = "post_reboot"
MODE_SAME_BOOT = "same_boot"
#: Park states a same-boot run reopens (the park closed them).
SAME_BOOT_REOPEN = frozenset({rp.ST_PANE_CLOSED, rp.ST_EXITED})

#: The iTerm landings that prove a resume tab can open (tmux / nothing do not).
_ITERM_LAUNCHERS = frozenset({"iterm_applescript", "iterm_api"})  # terminal.LAUNCHER_ITERM_*
#: A send that typed something but could not be correlated still counts as delivered.
_TYPED_CODES = frozenset({"delivery_unknown"})
#: Send refusals that will not go away by waiting.
_FATAL_SEND_CODES = frozenset({"background", "account_conflict"})


# --------------------------------------------------------------------------- #
# Seams
# --------------------------------------------------------------------------- #
def _default_probe() -> str:
    """One ``ccc terminal-probe`` launch; the launcher that landed it (``""``: none)."""
    from . import terminal

    return terminal.probe_launch()[1]


def _default_blockers(session_id: str, cwd: str, config_dir: str) -> list[str]:
    from . import core

    return core.resume_blockers(session_id, cwd, config_dir)


def _default_account_error(config_dir: str) -> str:
    """Why *config_dir*'s seat may not be billed now (``""``: fine)."""
    from . import accounts, config

    label = accounts.account_label(config_dir)
    if label and label in config.claude_disabled_accounts():
        return accounts.disabled_account_error(label)
    return ""


def _default_row_config_dir(session_id: str) -> str | None:
    """The stored row's ``config_dir`` (``None``: no such row)."""
    from .store import Store

    with Store() as store:
        row = store.get(session_id)
    return None if row is None else str(row.config_dir or "")


def _default_launch(session_id: str) -> str:
    """``ccc resume-job``'s checks + account-pinned launcher; its ``result`` (raises)."""
    from . import cli  # pylint: disable=cyclic-import  # resume-job's own checks + launcher

    args = argparse.Namespace(session_id=session_id, account=None, json=False)
    return str(cli._resume_job(args, None)["result"])  # pylint: disable=protected-access


def _default_release(token: str) -> str:
    """``tp dispatch hold -x -t TOKEN``; ``"released"`` or why not (never raises)."""
    exe = shutil.which("tp")
    if not exe:
        return "tp not found"
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv, the token is not a shell word
            [exe, "dispatch", "hold", "-x", "-t", token, "-j"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"tp failed: {type(exc).__name__}"
    if proc.returncode == 0:
        return "released"
    last = (proc.stderr or proc.stdout or "").strip().splitlines()
    return f"refused: {last[-1][:200]}" if last else f"refused: exit {proc.returncode}"


def _default_notify(message: str) -> None:
    """ONE push through the push hook, else the configured desktop channels."""
    from . import codex_login, config
    from .notify import notify

    if codex_login._push(message, Path.home()):  # pylint: disable=protected-access
        return
    notify("ccc reboot-resume", message, list(config.load_config().notify))


@dataclass
class ResumeDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of ``ccc reboot-resume`` (replaced wholesale in tests)."""

    bridge: Callable[[], BridgeDeps] = rp._default_bridge  # pylint: disable=protected-access
    send: Callable[[BridgeDeps, str, str], dict[str, Any]] = rp._default_send  # pylint: disable=protected-access
    probe: Callable[[], str] = _default_probe
    blockers: Callable[[str, str, str], list[str]] = _default_blockers
    account_error: Callable[[str], str] = _default_account_error
    row_config_dir: Callable[[str], str | None] = _default_row_config_dir
    launch: Callable[[str], str] = _default_launch
    release: Callable[[str], str] = _default_release
    notify: Callable[[str], None] = _default_notify
    boot_id: Callable[[], str] = rp.boot_id
    root: Callable[[], Path] = rp._default_root  # pylint: disable=protected-access
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    extra: dict[str, Any] = field(default_factory=dict)


class NotReady(RuntimeError):
    """iTerm cannot open a tab yet — exit :data:`EXIT_NOT_READY`, the next tick retries."""


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #
@contextmanager
def resume_lock(root: Path) -> Iterator[None]:
    """One recovery at a time (``flock`` on ``<root>/.resume.lock``; refuses when held)."""
    rp._ensure_dir(root)  # pylint: disable=protected-access
    fd = os.open(str(root / ".resume.lock"), os.O_RDWR | os.O_CREAT, rp.FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another `ccc reboot-resume` is running") from exc
        yield
    finally:
        os.close(fd)


def open_manifests(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Every readable manifest under *root* that is not ``done`` (oldest first)."""
    found: list[tuple[Path, dict[str, Any]]] = []
    if not root.is_dir():
        return found
    for path in sorted(root.glob("*.json")):
        try:
            data = rp.load_manifest(path)
        except (OSError, ValueError):
            continue
        if data.get("phase") != "done":
            found.append((path, data))
    return found


def mode_for(data: dict[str, Any], boot: str, force: bool) -> str | None:
    """``post_reboot`` / ``same_boot``, or ``None`` when this manifest is not ours yet."""
    if force or (data.get("boot_id") and data.get("boot_id") != boot):
        return MODE_POST_REBOOT
    if data.get("phase") == "parked":
        return MODE_SAME_BOOT
    return None  # the park of this boot is still running (or was interrupted): B3's -g


def resume_prompt(mode: str, generation: str, handoff: Path | None) -> str:
    """The text typed into each resumed session (no control characters)."""
    if mode == MODE_SAME_BOOT:
        head = (
            f"[ccc reboot-resume {generation}] The macOS update restart did NOT happen; "
            "ccc parked you for it and reopened you (same session id)."
        )
    else:
        head = (
            f"[ccc reboot-resume {generation}] Resumed after the macOS update restart "
            "(same session id)."
        )
    where = (
        f"Read your handoff {handoff} and continue from it."
        if handoff is not None
        else "There is no handoff: you were stopped mid-turn; reread your last turns and continue."
    )
    return (
        f"{head}\n{where}\nBackground tasks and subagents from before are gone — "
        "relaunch what is still needed."
    )


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #
class Resumer:
    """Drives one manifest's entries; every state change is saved before the next action."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        deps: ResumeDeps,
        bridge: BridgeDeps,
        path: Path,
        data: dict[str, Any],
        mode: str,
    ):
        self.deps = deps
        self.bridge = bridge
        self.path = path
        self.data = data
        self.mode = mode
        self.root = path.parent
        self._live: dict[str, Any] = {}

    # -- persistence ------------------------------------------------------- #
    def _stamp(self) -> str:
        return self.deps.now().isoformat(timespec="seconds")

    def save(self) -> None:
        self.data["updated_at"] = self._stamp()
        rp.write_manifest(self.path, self.data)

    @staticmethod
    def rec(entry: dict[str, Any]) -> dict[str, Any]:
        rec = entry.setdefault("resume", {})
        rec.setdefault("state", RS_PENDING)
        return rec

    def set_state(self, entry: dict[str, Any], state: str, reason: str = "") -> None:
        rec = self.rec(entry)
        rec["state"] = state
        rec["reason"] = reason
        rec["since"] = self._stamp()
        rec.setdefault("history", []).append({"state": state, "at": rec["since"], "reason": reason})
        self.save()

    def block(self, entry: dict[str, Any], reason: str) -> None:
        self.set_state(entry, RS_BLOCKED, reason)

    def note(self, entry: dict[str, Any], reason: str) -> None:
        rec = self.rec(entry)
        if rec.get("reason") != reason:
            rec["reason"] = reason
            self.save()

    # -- helpers ----------------------------------------------------------- #
    def refresh_live(self) -> None:
        self._live = {}
        for live in self.bridge.discover():
            if live.alive and live.session_id:
                self._live[live.session_id] = live

    def handoff(self, entry: dict[str, Any]) -> Path | None:
        path = rp.handoff_path(self.root, str(self.data["generation"]), str(entry["session_id"]))
        return path if rp.handoff_ok(path, str(self.data["generation"])) else None

    def _since(self, entry: dict[str, Any]) -> datetime | None:
        raw = self.rec(entry).get("since")
        try:
            return datetime.fromisoformat(str(raw)) if raw else None
        except ValueError:
            return None

    # -- steps ------------------------------------------------------------- #
    def step(self, entry: dict[str, Any]) -> None:
        """Advance *entry* as far as it can go in this pass."""
        state = self.rec(entry)["state"]
        if state == RS_PENDING:
            self._start(entry)
        state = self.rec(entry)["state"]
        if state in (RS_OPEN_INTENT, RS_TAB_OPENED):
            self._await_live(entry)
        if self.rec(entry)["state"] == RS_LIVE_FOUND:
            self._prompt(entry)

    def _start(self, entry: dict[str, Any]) -> None:
        sid = str(entry["session_id"])
        park_state = entry.get("state")
        live = self._live.get(sid)
        if self.mode == MODE_SAME_BOOT and park_state not in SAME_BOOT_REOPEN:
            why = "still running" if live is not None else "not running"
            self.set_state(entry, RS_LEFT_RUNNING, f"same boot, park state {park_state}: {why}")
            return
        if live is not None:
            if getattr(live, "conflict", False):
                self.block(entry, "account_conflict: live under two accounts")
                return
            self.set_state(entry, RS_LIVE_FOUND, "already live")
            return
        self._reopen(entry)

    def _reopen(self, entry: dict[str, Any]) -> None:
        sid = str(entry["session_id"])
        config_dir = str(entry.get("config_dir") or "")
        blockers = self.deps.blockers(sid, str(entry.get("cwd") or ""), config_dir)
        if blockers:
            self.block(entry, f"resume_blockers: {blockers[0]}")
            return
        account = self.deps.account_error(config_dir)
        if account:
            self.block(entry, f"account: {account}")
            return
        row_dir = self.deps.row_config_dir(sid)
        if row_dir is None:
            self.block(entry, "no_session: no ccc row for this session")
            return
        if row_dir and config_dir and os.path.realpath(row_dir) != os.path.realpath(config_dir):
            self.block(entry, "account_changed: the session row bills another account now")
            return
        rec = self.rec(entry)
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        self.set_state(entry, RS_OPEN_INTENT, "")  # durable BEFORE the tab opens
        try:
            result = self.deps.launch(sid)
        except BridgeError as exc:
            if exc.code == "no_tab" and rec["attempts"] < MAX_OPEN_ATTEMPTS:
                # Nothing opened (the launcher said so): back to pending, retried.
                self.set_state(entry, RS_PENDING, f"no_tab: {exc.message}")
            else:
                self.block(entry, f"{exc.code}: {exc.message}")
            return
        if result == "focused":  # live after all (resume-job's own live check)
            self.set_state(entry, RS_LIVE_FOUND, "live at launch time")
            return
        self.set_state(entry, RS_TAB_OPENED, "")

    def _await_live(self, entry: dict[str, Any]) -> None:
        """A tab was (or may have been) opened: wait for the session, never open another."""
        sid = str(entry["session_id"])
        if sid in self._live:
            self.set_state(entry, RS_LIVE_FOUND, "came up after the reopen")
            return
        since = self._since(entry)
        if since is not None and self.deps.now() - since > timedelta(minutes=OPEN_GRACE_MIN):
            state = self.rec(entry)["state"]
            self.block(entry, f"not_live: no live session {OPEN_GRACE_MIN} min after {state}")
            return
        self.note(entry, "waiting_for_session")

    def _prompt(self, entry: dict[str, Any]) -> None:
        text = resume_prompt(self.mode, str(self.data["generation"]), self.handoff(entry))
        try:
            data = self.deps.send(self.bridge, str(entry["session_id"]), text)
        except BridgeError as exc:
            if exc.code in _TYPED_CODES:
                self.set_state(entry, RS_PROMPT_DELIVERED, exc.code)
            elif exc.code in _FATAL_SEND_CODES:
                self.block(entry, f"{exc.code}: the resume prompt cannot be sent")
            else:
                self.note(entry, exc.code)
            return
        rec = self.rec(entry)
        rec["delivery_id"] = data.get("delivery_id")
        self.set_state(entry, RS_PROMPT_DELIVERED, "")

    # -- the run ----------------------------------------------------------- #
    def pending(self) -> list[dict[str, Any]]:
        return [e for e in self.data["entries"] if self.rec(e)["state"] not in RESOLVED]

    def run(self, until_mono: float) -> None:
        meta = self.data.setdefault("resume", {})
        if meta.get("mode") != self.mode:
            meta.update({"mode": self.mode, "started_at": self._stamp()})
            self.save()
        while True:
            self.refresh_live()
            for entry in self.pending():
                self.step(entry)
            if not self.pending() or self.deps.monotonic() >= until_mono:
                break
            self.deps.sleep(PASS_SEC)
        if not self.pending():
            self.finish()

    def finish(self) -> None:
        """Every entry resolved: release the hold, ONE notification, mark done.

        Each step is recorded before the next, and ``done`` comes last: a run interrupted
        in between finds the manifest still open with nothing pending and finishes only the
        missing steps (the hold is never released twice, the notification not resent once
        recorded).
        """
        meta = self.data.setdefault("resume", {})
        token = self.data.get("hold_token")
        if token and not meta.get("hold_release"):
            meta["hold_release"] = self.deps.release(str(token))
            self.save()
        counts = outcome_counts(self.data)
        meta["counts"] = counts
        if not meta.get("notified_at"):
            self.deps.notify(notification(self.data, self.mode, counts))
            meta["notified_at"] = self._stamp()
            self.save()
        self.data["phase"] = "done"
        meta["done_at"] = self._stamp()
        self.save()


def outcome_counts(data: dict[str, Any]) -> dict[str, int]:
    """resumed (prompted, with a handoff) / hard (prompted without one, or left running) /
    blocked."""
    counts = {"resumed": 0, "hard": 0, "blocked": 0}
    for entry in data.get("entries", []):
        rec = entry.get("resume") or {}
        state = rec.get("state")
        if state == RS_BLOCKED:
            counts["blocked"] += 1
        elif state == RS_LEFT_RUNNING:
            counts["hard"] += 1
        elif state == RS_PROMPT_DELIVERED:
            counts["resumed" if rec.get("had_handoff") else "hard"] += 1
    return counts


def notification(data: dict[str, Any], mode: str, counts: dict[str, int]) -> str:
    what = "after the macOS update restart" if mode == MODE_POST_REBOOT else "(no restart happened)"
    return (
        f"ccc reboot-resume {data.get('generation')} {what}: {counts['resumed']} resumed, "
        f"{counts['hard']} hard, {counts['blocked']} blocked"
    )


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def _wait_for_iterm(deps: ResumeDeps) -> str:
    """The launcher once iTerm opens a tab; :class:`NotReady` after :data:`PROBE_WAIT_SEC`."""
    give_up = deps.monotonic() + PROBE_WAIT_SEC
    while True:
        launcher = deps.probe()
        if launcher in _ITERM_LAUNCHERS:
            return launcher
        if deps.monotonic() >= give_up:
            raise NotReady(
                f"iTerm cannot open a tab yet (probe landed {launcher or 'nowhere'}) — "
                "the next tick retries"
            )
        deps.sleep(PROBE_RETRY_SEC)


def _summary(path: Path, data: dict[str, Any], mode: str | None) -> dict[str, Any]:
    return {
        "generation": data.get("generation"),
        "manifest": str(path),
        "mode": mode,
        "phase": data.get("phase"),
        "counts": outcome_counts(data),
        "hold_release": (data.get("resume") or {}).get("hold_release"),
        "entries": [
            {
                "session_id": e.get("session_id"),
                "park_state": e.get("state"),
                "resume_state": (e.get("resume") or {}).get("state", RS_PENDING),
                "reason": (e.get("resume") or {}).get("reason", ""),
            }
            for e in data.get("entries", [])
        ],
    }


def _mark_handoffs(resumer: Resumer) -> None:
    """Record per entry whether a handoff existed (the notification's resumed/hard split)."""
    for entry in resumer.data["entries"]:
        rec = resumer.rec(entry)
        if "had_handoff" not in rec:
            rec["had_handoff"] = resumer.handoff(entry) is not None


def resume(
    deps: ResumeDeps,
    *,
    manifest: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One recovery run over the open manifests; the result (raises ``RuntimeError``)."""
    root = deps.root()
    boot = deps.boot_id()
    if not boot and not force:
        raise RuntimeError("cannot read the boot id (kern.boottime) — nothing resumed")
    if manifest is not None:
        data = rp.load_manifest(manifest)
        picked = [] if data.get("phase") == "done" else [(manifest, data)]
    else:
        picked = open_manifests(root)
    work = [(p, d, mode_for(d, boot, force)) for p, d in picked]
    result: dict[str, Any] = {"boot_id": boot, "dry_run": dry_run, "manifests": []}
    if dry_run:
        result["manifests"] = [_summary(p, d, m) for p, d, m in work]
        return result
    lock_root = manifest.parent if manifest is not None else root
    with resume_lock(lock_root):
        if any(m == MODE_POST_REBOOT for _, _, m in work):
            result["launcher"] = _wait_for_iterm(deps)
        bridge = deps.bridge() if any(m for _, _, m in work) else None
        until = deps.monotonic() + RUN_SEC
        for path, data, mode in work:
            if mode is not None and bridge is not None:
                resumer = Resumer(deps, bridge, path, data, mode)
                _mark_handoffs(resumer)
                resumer.run(until)
            result["manifests"].append(_summary(path, data, mode))
    return result


def _print(result: dict[str, Any], as_json: bool, out: Any) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
        return
    head = "dry run — " if result.get("dry_run") else ""
    if not result["manifests"]:
        print(f"{head}reboot-resume: no open manifest", file=out)
    for m in result["manifests"]:
        mode = m["mode"] or "skipped (park of this boot not finished)"
        print(
            f"{head}reboot-resume {m['generation']} [{mode}] {m['phase']}: {m['counts']}", file=out
        )
        if m.get("hold_release"):
            print(f"  tp hold: {m['hold_release']}", file=out)
        for e in m["entries"]:
            why = f" ({e['reason']})" if e.get("reason") else ""
            print(f"  {e['session_id']}  {e['park_state']} → {e['resume_state']}{why}", file=out)


def run(args: argparse.Namespace, deps: ResumeDeps | None = None) -> int:
    """``ccc reboot-resume`` entry point."""
    try:
        result = resume(
            deps or ResumeDeps(),
            manifest=Path(args.manifest).expanduser() if args.manifest else None,
            force=args.force,
            dry_run=args.dry_run,
        )
    except NotReady as exc:
        print(f"not ready: {exc}", file=sys.stderr)
        return EXIT_NOT_READY
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print(result, args.json, sys.stdout)
    return 0
