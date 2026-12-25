#!/usr/bin/env python3
"""``ccc prepare-restart`` — park every open session before an attended restart (tp#3247).

The daytime counterpart of the update night: the user starts it in a plain shell, waits for
its verdict and restarts the Mac himself. It never starts an update, a restart or a logout.

* **Prepare** (no mode flag): refused inside a Claude session (it would wait for itself),
  with a park manifest already open, while the night drill is armed, or without the tp hold
  (a Mac without any tp database has no dispatcher to hold: it goes on, :data:`NO_HOLD`).
  Then the night's own hold-and-park step (:func:`update_window.attended_park`) with
  ``reopen_idle``: a working session writes its handoff and is closed, an idle one stays open
  and is reopened after the restart, headless work checkpoints. ``window_end`` (now +
  ``-w``) is recorded: without a restart the login agent brings everything back then.
* **The last look** (:func:`last_look`) decides the verdict, and ``-s`` repeats it: a fresh
  list of the live sessions of all accounts against the manifest, the registry records nobody
  can read, the ``claude`` processes with a terminal but no record (:func:`strays`), the
  input box of every open session, and the headless ledger. It works on a copy of the
  manifest and writes nothing. :data:`SAFE` only with no problem left; every doubt is a
  problem. Typed text is never printed or stored, only its length.
* **Undo** (``-u``): an interrupted park is finished without another round over the sessions
  (``park(finish_only=True)``), then the landed same-boot resume of this manifest runs.
* **Dry run** (``-n``): the inventory a real run would record. Reads no input box, takes no
  hold.

``-o`` is the rehearsal: only the named sessions, no headless work, never :data:`SAFE`.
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
import copy
import json
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import reboot_headless as rh
from . import reboot_park as rp
from . import reboot_resume as rr
from . import tp_database
from . import update_window as uw
from .bridge_json import BridgeError
from .livestatus import pid_alive
from .transfer_store import AUTHORIZED, DEFERRED

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps
    from .models import LiveSession

SAFE = "SAFE TO RESTART"
NOT_YET = "NOT YET"
REHEARSAL = "REHEARSAL"
#: The hold ends one hour after the wait and ``tp`` refuses one longer than 12 h.
WAIT_MAX_MIN = int((uw.HOLD_MAX - uw.HOLD_GRACE).total_seconds() // 60)
HOLD_REASON = "ccc prepare-restart"
#: Said once, instead of the hold, where tp has no database (:mod:`tp_database`).
NO_HOLD = "No tp database on this Mac: no tp dispatcher to hold, going on without a hold."
HEADLESS_POLL_SEC = 15.0
RECORD_RETRY_SEC = 0.3
EXIT_INTERRUPTED = 130
AGAIN = "`ccc prepare-restart -u`, then prepare again"
NOT_REOPENED = "Codex sessions and plain shells do not come back after the restart."
SAFE_ADVICE = (
    "Do not use the Claude tabs any more: restart now. If time has passed, run "
    "`ccc prepare-restart -s` first."
)


# --------------------------------------------------------------------------- #
# What the registry cannot show
# --------------------------------------------------------------------------- #
def _read_record(path: Path) -> tuple[str, int]:
    """``(why it is unreadable, its pid)`` of one ``sessions/<pid>.json``."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or not str(doc.get("sessionId") or ""):
            return "no session id", 0
        pid = int(doc.get("pid") or 0)
    except (OSError, ValueError, TypeError) as exc:
        return type(exc).__name__, 0
    return ("", pid) if pid > 0 else ("no process id", 0)


def unreadable_records(
    homes: Iterable[Path],
    alive: Callable[[int], bool] = pid_alive,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[str], set[int]]:
    """``(problems, the pids that have a readable record)`` over every account's registry.

    A record that does not parse is read once more (a session rewrites it all the time) and
    counts unless the process its file name gives is gone."""
    problems: list[str] = []
    known: set[int] = set()
    for home in homes:
        folder = home / "sessions"
        try:
            paths = sorted(folder.glob("*.json")) if folder.is_dir() else []
        except OSError as exc:
            problems.append(f"the session records in {folder} are unreadable ({exc.strerror})")
            continue
        for path in paths:
            why, pid = _read_record(path)
            if why:
                sleep(RECORD_RETRY_SEC)
                why, pid = _read_record(path)
            if not why:
                known.add(pid)
                continue
            gone = path.stem.isdigit() and not alive(int(path.stem))
            if path.exists() and not gone:
                problems.append(
                    f"the session record {path} is unreadable ({why}): find its tab and close it"
                )
    return problems, known


def _headless_argv(argv: list[str]) -> bool:
    options = argv[1 : argv.index("--")] if "--" in argv else argv[1:]
    return "-p" in options or "--print" in options


def unrecorded_processes(
    table: dict[int, Any], known: set[int], argv_of: Callable[[int], list[str] | None]
) -> list[str]:
    """One problem per interactive ``claude`` process with a terminal and no record. The
    parents and children of a recorded one belong to that session."""
    from . import snapshot, terminal

    if not table:
        return ["the process list is unreadable: run `-s` again"]
    found = []
    for pid, row in sorted(table.items()):
        tty = terminal.pid_tty(pid, table)
        if pid in known or not tty or "claude" not in row.command:
            continue
        argv = argv_of(pid) or row.command.split()
        if not snapshot.is_claude_argv(argv) or _headless_argv(argv):
            continue
        if any(
            terminal.pid_descends_from(pid, k, table) or terminal.pid_descends_from(k, pid, table)
            for k in known
            if k in table
        ):
            continue
        found.append(
            f"a claude process without a session record runs on {tty} (pid {pid}): close that tab"
        )
    return found


def strays() -> list[str]:
    """Every open Claude session the registry cannot show, as problems (read-only)."""
    from . import config, snapshot, terminal

    problems, known = unreadable_records(config.claude_config_dirs().values())

    def argv_of(pid: int) -> list[str] | None:
        full = snapshot.procargs_full(pid)
        return full[1] if full else None

    return problems + unrecorded_processes(terminal.ps_table(), known, argv_of)


# --------------------------------------------------------------------------- #
# Seams
# --------------------------------------------------------------------------- #
@dataclass
class PrepareDeps:
    """Every side effect: the landed park, resume and tick seams, plus the last look's own."""

    park: rp.ParkDeps = field(default_factory=rp.ParkDeps)
    resume: rr.ResumeDeps = field(default_factory=rr.ResumeDeps)
    tick: uw.TickDeps = field(default_factory=uw.TickDeps)
    strays: Callable[[], list[str]] = strays
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    #: Progress lines while the park runs (stderr with ``-j``).
    say: Callable[[str], None] = print


def _inside_claude(env: Mapping[str, str]) -> bool:
    return any(env.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"))


def _clock(deps: PrepareDeps, when: datetime) -> str:
    return when.astimezone(deps.tick.tz).strftime("%H:%M")


def _label(bridge: BridgeDeps, sid: str, cwd: str, tty: str) -> str:
    """How a session is named to the user: short id, name, folder and tty."""
    try:
        with bridge.store() as store:
            row = store.get(sid)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # a label only
        row = None
    name = str((row.name or row.short_aim or "") if row is not None else "")[:60]
    parts = [sid[:8], f'"{name}"' if name else "", Path(cwd).name, tty.removeprefix("/dev/")]
    return " ".join(p for p in parts if p)


def _waits(raw_status: str) -> bool:
    """The session waits for the user's answer."""
    raw = raw_status.strip().lower()
    return raw.startswith("wait") or raw == "blocked"


# --------------------------------------------------------------------------- #
# The last look and the verdict
# --------------------------------------------------------------------------- #
#: Problem kinds of an input box.
BOX_DRAFT = "draft"
BOX_ACTIVE = "active"
BOX_UNREADABLE = "box"


def _transcript_stamp(entry: dict[str, Any]) -> tuple[int, int] | None:
    path = rp.own_transcript(entry)
    if path is None:
        return None
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def only_waits(
    activity: Callable[[dict[str, Any]], str], entry: dict[str, Any]
) -> Callable[[], str]:
    """The proof for ONE box read that the session of *entry* only waits (``""``), else why
    not: the park's own rule (*activity*), read anew on every call. A later call also refuses
    when the transcript changed since the first one: a whole turn may have run in between."""
    first: list[tuple[int, int] | None] = []

    def proof() -> str:
        if not first:
            first.append(_transcript_stamp(entry))
        why = activity(entry)
        if not why and _transcript_stamp(entry) != first[0]:
            why = "a turn ran while its box was read"
        return why

    return proof


def read_box(
    bridge: BridgeDeps, live: LiveSession, waits_only: Callable[[], str], *, reopens: bool
) -> tuple[str, str]:
    """``("", "")`` when *live*'s input box is provably empty, else ``(kind, what to do)``.
    *waits_only*: :func:`only_waits`; *reopens*: the tab comes back after the restart, so it
    must not be closed by hand (a closed one is not reopened)."""
    from . import bridge_target

    try:
        tab = bridge_target.tab_for(bridge, live)
        why = rp.no_draft_read(bridge, tab)
        if not why:
            bridge_target.guard_input_empty(
                bridge, tab, live, False, strict=True, waits_only=waits_only
            )
            return "", ""
    except BridgeError as exc:
        if exc.code == "input_not_empty":
            chars = (exc.data or {}).get("input_chars", "some")
            return BOX_DRAFT, (
                f"typed text is waiting in its input box ({chars} characters): send it, or copy "
                "it and clear the box"
            )
        if exc.code == "user_active":
            return BOX_ACTIVE, (
                "you are typing in this tab: leave it alone for half a minute, then "
                "`ccc prepare-restart -s`"
            )
        why = exc.message.split(" — ")[0]
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        why = type(exc).__name__  # never the text: it could quote the box
    advice = "look at the tab, save typed text, then close it"
    if reopens:
        advice = (
            "look at the tab: if text is typed there, send it, or copy it and clear the box. Then "
            "leave the tab open, it reopens after the restart; an empty box loses nothing"
        )
    return BOX_UNREADABLE, f"ccc cannot read its input box ({why}): {advice}"


class _Look:  # pylint: disable=too-many-instance-attributes  # one pass over one manifest
    """One last look over a private copy of the manifest."""

    def __init__(self, deps: PrepareDeps, path: Path, data: dict[str, Any]):
        self.deps = deps
        self.path = path
        self.data = copy.deepcopy(data)
        self.gen = str(data.get("generation") or path.stem)
        self.rehearsal = bool(data.get("only"))
        self.bridge = deps.park.bridge()
        self.live: dict[str, LiveSession] = {}
        self.problems: list[dict[str, str]] = []
        self.notes: list[str] = []
        self.closed = 0
        self.idle = 0

    def problem(self, kind: str, text: str, sid: str = "", label: str = "") -> None:
        self.problems.append({"kind": kind, "session_id": sid, "label": label, "text": text})

    def run(self) -> None:
        """Every check; a manifest that is not a finished park of this boot ends it early."""
        if not self._manifest_ok():
            return
        try:
            self.live = {
                s.session_id: s for s in self.bridge.discover() if rp.interactive_claude(s)
            }
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            self.problem("registry", f"the list of open sessions is unreadable ({exc})")
            return
        for entry in self.data["entries"]:
            self._entry(entry)
        if not self.rehearsal:
            self._outside()
            self._headless()

    def _manifest_ok(self) -> bool:
        tick = self.deps.tick
        relation = rp.compare_boots(self.data.get("boot_id"), tick.boot_id())
        if relation != rp.BOOT_SAME:
            text = "the Mac has restarted since: the login agent (`ccc reboot-resume`) goes on"
            if relation == rp.BOOT_UNKNOWN:
                text = rp.boot_unknown_reason(self.data.get("boot_id"), tick.boot_id())
            self.problem("boot", text)
            return False
        if rp.resume_begun(self.data):
            self.problem("resume", "the sessions are already being brought back; finish: `-u`")
            return False
        if self.data.get("phase") != "parked":
            self.problem(
                "park",
                "the preparation is still running or was interrupted: wait for it, or `-u`",
            )
            return False
        end = _instant(self.data.get("window_end"))
        if end is None or tick.now() >= end:
            self.problem("window", f"the waiting time is over: {AGAIN}")
        return True

    # -- one session ------------------------------------------------------- #
    def _entry(self, entry: dict[str, Any]) -> None:
        sid, state = str(entry["session_id"]), str(entry["state"])
        live = self.live.get(sid)
        label = _label(self.bridge, sid, str(entry.get("cwd") or ""), str(entry.get("tty") or ""))
        before = len(self.problems)
        if state == rp.ST_IDLE_SKIPPED:
            self.idle += live is not None
            if live is None:
                self.notes.append(f"{label}: its tab was closed since")
                return
            self._idle(entry, live, label)
        elif state in (rp.ST_EXITED, rp.ST_PANE_CLOSED):
            self._closed(entry, live, label)
        elif state == rp.ST_REFUSED and live is None:
            self.notes.append(f"{label}: closed by hand, it does not come back by itself")
            return
        else:
            self._not_closed(entry, live, label)
        if live is not None and state != rp.ST_IDLE_SKIPPED:
            self._box(entry, live, label, quiet=len(self.problems) > before)

    @staticmethod
    def _now(entry: dict[str, Any], live: LiveSession) -> dict[str, Any]:
        """*entry* with what the registry says of its session now."""
        return {
            **entry,
            "pid": live.pid,
            "raw_status": live.raw_status,
            "config_dir": live.config_dir or entry.get("config_dir"),
        }

    def _box(
        self,
        entry: dict[str, Any],
        live: LiveSession,
        label: str,
        *,
        quiet: bool,
        reopens: bool = False,
    ) -> None:
        """The input box; *quiet* = the session is listed already, so only a draft is news."""
        proof = only_waits(self.deps.park.activity, self._now(entry, live))
        kind, text = read_box(self.bridge, live, proof, reopens=reopens)
        if kind and not (quiet and kind != BOX_DRAFT):
            self.problem(kind, text, live.session_id, label)

    def _idle(self, entry: dict[str, Any], live: LiveSession, label: str) -> None:
        sid = live.session_id
        now = self._now(entry, live)
        missing = str(entry.get(rp.CONVERSATION_MISSING) or "")
        if not missing:
            found = self.deps.park.conversation(now)
            missing = "" if found == rp.NEVER_PROMPTED else found
        refusal = "" if missing else self.deps.resume.reopen_check(now).refusal
        if missing:
            self.problem(
                "conversation",
                f"its conversation is missing ({missing}), it could not reopen: copy what you "
                "need, then close the tab",
                sid,
                label,
            )
        elif refusal:
            self.problem(
                "reopen", f"it would not reopen ({refusal}): fix that or close it", sid, label
            )
        busy = self.deps.park.activity(now)
        if _waits(live.raw_status):
            self.problem("waiting", "it waits for your answer: answer it, then `-s`", sid, label)
        elif busy:
            self.problem(
                "working", f"it is working now ({busy}): let it finish, then `-s`", sid, label
            )
        self._box(entry, live, label, quiet=bool(busy), reopens=not (missing or refusal))

    def _closed(self, entry: dict[str, Any], live: LiveSession | None, label: str) -> None:
        sid = str(entry["session_id"])
        if live is not None:
            self.problem(
                "reopened",
                "it was opened again after its handoff: close the tab (what you did there is not "
                f"in the handoff), or {AGAIN}",
                sid,
                label,
            )
            return
        if self._stored(entry):
            self.closed += 1
            return
        self.problem("handoff", f"it is closed but its handoff is not stored: {AGAIN}", sid, label)

    def _stored(self, entry: dict[str, Any]) -> bool:
        """The clean-exit receipt and the transfer that carries the handoff are both there."""
        tid = str(entry.get("transfer_id") or "")
        if not tid or not entry.get("exit_receipt") or entry.get("transfer_revoked"):
            return False
        transfer = self.deps.resume.transfer(tid)
        return transfer is not None and transfer.get("state") in (DEFERRED, AUTHORIZED)

    def _not_closed(self, entry: dict[str, Any], live: LiveSession | None, label: str) -> None:
        sid = str(entry["session_id"])
        why = str(entry.get("hard_reason") or entry.get("reason") or entry["state"])
        if entry["state"] == rp.ST_REFUSED:
            text = f"ccc could not prepare it ({why}): save typed text and close the tab yourself"
            self.problem("refused", text, sid, label)
            return
        accept = "or restart anyway: it then comes back with the bare facts only"
        if entry.get(rp.EXIT_UNCONFIRMED):
            accept = "or restart anyway: its handoff is stored, but ccc could not close it"
        if live is not None and _waits(live.raw_status):
            text = f"no handoff, it waits for your answer: answer it, then {AGAIN}; {accept}"
            self.problem("waiting", text, sid, label)
            return
        state = "closed without a proven handoff" if live is None else "still open, no clean close"
        self.problem("degraded", f"{state} ({why}): {AGAIN}; {accept}", sid, label)

    # -- what the manifest does not hold ----------------------------------- #
    def _outside(self) -> None:
        known = {str(e["session_id"]) for e in self.data["entries"]}
        for sid, live in sorted(self.live.items()):
            if sid in known:
                continue
            label = _label(self.bridge, sid, live.cwd, "")
            text = f"it was opened after the preparation: close the tab, or {AGAIN}"
            self.problem("unknown", text, sid, label)
            self._box({"session_id": sid, "cwd": live.cwd}, live, label, quiet=True)
        try:
            found = self.deps.strays()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            found = [f"the registry and process check failed ({type(exc).__name__}: {exc})"]
        for text in found:
            self.problem("stray", text)

    def _headless(self) -> None:
        self.deps.say("  checking the headless work")
        try:
            rh.checkpoint(self.deps.tick.headless, self.data, self.gen, ask=False)
            book = self.data["headless"]["readout"]
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            self.problem("headless", f"the headless ledger is unreadable ({exc})")
            return
        if book["headless_ready"]:
            return
        for entry in book["entries"]:
            if not entry["done"]:
                ident = entry.get("worker") or entry.get("launch") or entry.get("pid")
                self.problem(
                    "headless",
                    f"headless {entry['kind']} {ident} is not stopped yet "
                    f"({entry.get('detail') or 'waiting'}): wait, then `-s`",
                )
        for failure in book["coverage_failures"]:
            self.problem("headless", f"headless work ccc cannot vouch for: {failure}")
        if not any(p["kind"] == "headless" for p in self.problems):
            self.problem("headless", "the headless ledger is not ready: wait, then `-s`")


def _instant(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def last_look(deps: PrepareDeps, path: Path, data: dict[str, Any]) -> dict[str, Any]:
    """The verdict over the manifest *data* at *path*; read-only."""
    look = _Look(deps, path, data)
    look.run()
    verdict = NOT_YET if look.problems else SAFE
    if look.rehearsal:
        verdict = REHEARSAL
    return {
        "verdict": verdict,
        "rc": 1 if look.problems else 0,
        "generation": look.gen,
        "manifest": str(path),
        "window_end": data.get("window_end"),
        "closed": look.closed,
        "idle": look.idle,
        "problems": look.problems,
        "notes": look.notes,
    }


def _print_verdict(deps: PrepareDeps, result: dict[str, Any]) -> None:
    end = _instant(result["window_end"])
    until = _clock(deps, end) if end else "?"
    print(result["verdict"])
    print(
        f"  {result['closed']} session(s) closed with their handoff, {result['idle']} idle tab(s) "
        "stay open and reopen after the restart"
    )
    for p in result["problems"]:
        print(f"  - {p['label']}: {p['text']}" if p["label"] else f"  - {p['text']}")
    for note in result["notes"]:
        print(f"  ({note})")
    print(NOT_REOPENED)
    if result["verdict"] == SAFE:
        print(SAFE_ADVICE)
    if not any(p["kind"] in ("boot", "resume") for p in result["problems"]):
        print(f"Without a restart everything comes back after {until}, or now with -u.")


# --------------------------------------------------------------------------- #
# Prepare
# --------------------------------------------------------------------------- #
def refusals(deps: PrepareDeps) -> list[str]:
    """Why a preparation must not start now (the tp hold is tried last, by the park)."""
    found = []
    if _inside_claude(deps.env):
        found.append("this is a Claude session: run it in a plain terminal tab")
    for path, data in rr.open_manifests(deps.tick.root()):
        how = "look with -s, go back with -u"
        if not data.get(rp.REOPEN_IDLE):
            how = "bring it back first: `ccc reboot-resume`"
        found.append(f"a preparation is already open ({path.stem}): {how}")
    if deps.tick.drill_armed():
        found.append("the night drill is armed: `ccc update-window-drill -u` disarms it")
    return found


def _pending_line(deps: PrepareDeps) -> str:
    """A pending macOS update, only named: it is never needed and never started."""
    pending, detail = deps.tick.pending()
    if pending:
        return "A macOS update that needs a restart is waiting; ccc does not start it."
    return f"macOS update: {detail} (none is needed)."


def _unknown_only(deps: PrepareDeps, only: list[str]) -> list[str]:
    live = {s.session_id for s in deps.park.bridge().discover() if rp.interactive_claude(s)}
    return [sid for sid in only if sid not in live]


def _waiting_text(state: str, reason: str) -> str:
    """What a session the park could not move on is really waiting for (``""`` = nothing to
    say beyond its state), from the parker's *reason*."""
    before = {
        rp.ST_PENDING: "",
        rp.ST_HANDOFF_VALID: "handoff written, ",
        rp.ST_TRANSFER_DEFERRED: "handoff stored, ",
    }.get(state)
    if before is None:
        return ""
    _, found, work = reason.partition("(in flight: ")
    if found:
        return f"{before}waiting for its background work: {work.removesuffix(')')}"
    if state != rp.ST_PENDING or not reason or reason.startswith("busy:"):
        return ""
    known = {
        "user_active": "waiting until nobody types in its tab",
        "input_not_empty": "waiting: typed text is in its input box",
    }
    return known.get(reason, f"waiting ({reason})")


class _Progress:
    """The lines printed while the park runs: a session's state changes and who waits."""

    TEXT = {
        rp.ST_PENDING: "waiting for the end of its turn",
        rp.ST_ASKED: "asked for its handoff",
        rp.ST_TRANSFER_DEFERRED: "handoff stored",
        rp.ST_EXITED: "closed",
        rp.ST_PANE_CLOSED: "closed",
        rp.ST_IDLE_SKIPPED: "idle, stays open",
    }

    def __init__(self, deps: PrepareDeps):
        self.deps = deps
        self.bridge = deps.park.bridge()
        self.seen: dict[str, str] = {}

    def __call__(self, data: dict[str, Any]) -> None:
        try:
            raw = {s.session_id: s.raw_status for s in self.bridge.discover()}
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            raw = {}  # the park itself judges an unreadable registry
        for entry in data["entries"]:
            sid, state = str(entry["session_id"]), str(entry["state"])
            text = _waiting_text(state, str(entry.get("reason") or "")) or self.TEXT.get(state, "")
            if state in rp.RUNNING_STATES and _waits(raw.get(sid) or ""):
                text = "WAITS FOR YOUR ANSWER in its tab"
            if not text or self.seen.get(sid) == text:
                continue
            self.seen[sid] = text
            tty = str(entry.get("tty") or "")
            label = _label(self.bridge, sid, str(entry.get("cwd") or ""), tty)
            self.deps.say(f"  {label}: {text}")


def _attended_tick(
    deps: PrepareDeps, only: list[str], deadline_min: float, tokens: list[str]
) -> uw.TickDeps:
    """The tick's seams with the attended park in place of the night's."""
    tick, progress = deps.tick, _Progress(deps)

    def hold(until: datetime, reason: str) -> tuple[str | None, str]:
        token, detail = tick.hold(until, reason)
        if token:
            tokens.append(token)
        elif detail == tp_database.MISSING:
            deps.say(NO_HOLD)
        return token, detail

    def park(  # the shape of TickDeps.park
        token: str | None,
        generation: str,
        fields: dict[str, Any] | None,
        on_open: uw.OnOpen | None,
        on_pass: uw.OnOpen | None = None,
    ) -> dict[str, Any]:
        def each_pass(path: Path, data: dict[str, Any]) -> None:
            if on_pass is not None:
                on_pass(path, data)
            progress(data)

        return rp.park(
            deps.park,
            generation=generation,
            hold_token=token,
            fields=fields,
            on_open=on_open,
            on_pass=each_pass,
            only=only,
            deadline_min=deadline_min,
            reopen_idle=True,
        )

    fresh = copy.copy(tick)
    fresh.hold, fresh.park = hold, park
    return fresh


def _wait_headless(deps: PrepareDeps, tick: uw.TickDeps, path: Path) -> None:
    """Poll the headless ledger until it is ready or the park deadline is reached."""
    said = False
    while True:
        data = rp.load_manifest(path)
        ready = ((data.get("headless") or {}).get("readout") or {}).get("headless_ready")
        deadline = _instant(data.get("deadline_at"))
        if ready or deadline is None or tick.now() >= deadline:
            return
        if not said:
            deps.say("  waiting for the headless work to stop")
            said = True
        deps.park.sleep(HEADLESS_POLL_SEC)
        uw.poll_headless(tick, path)


def prepare(
    deps: PrepareDeps, only: list[str], deadline_min: float, wait_min: float
) -> tuple[int, dict[str, Any]]:
    """Hold, park, wait for the headless work, then the verdict."""
    found = refusals(deps)
    if not found and only:
        found = [f"no open Claude session {sid}" for sid in _unknown_only(deps, only)]
    if found:
        return 1, {"error": "; ".join(found)}
    deps.say(_pending_line(deps))
    end = deps.tick.now() + timedelta(minutes=wait_min)
    fields: dict[str, Any] = {"attended": True}
    if only:
        fields["headless_only"] = {"launches": [], "workers": []}
    tokens: list[str] = []
    tick = _attended_tick(deps, only, deadline_min, tokens)
    try:
        rc, record = uw.attended_park(tick, end, HOLD_REASON, fields)
        opened = rr.open_manifests(tick.root())
        path = next((p for p, _ in opened if p.stem == record.get("generation")), None)
        if path is None:
            why = record.get("hold") if record.get("action") == "hold_refused" else None
            return 1, {
                "error": f"{record.get('result')}{f' ({why})' if why else ''}: nothing parked"
            }
        if rc:
            return 1, {"error": f"{record.get('result')}; look with -s, go back with -u"}
        if not only:
            _wait_headless(deps, tick, path)
        result = last_look(deps, path, rp.load_manifest(path))
    except KeyboardInterrupt:
        if not rr.open_manifests(tick.root()):
            if tokens:  # a hold without a manifest: nothing else would ever release it
                tick.release(tokens[0])
            return EXIT_INTERRUPTED, {"error": "interrupted before anything was parked"}
        return EXIT_INTERRUPTED, {
            "error": "interrupted: `ccc prepare-restart -s` shows what is parked, -u goes back"
        }
    return int(result["rc"]), result


# --------------------------------------------------------------------------- #
# -s, -u and -n
# --------------------------------------------------------------------------- #
def _opened(deps: PrepareDeps) -> tuple[Path, dict[str, Any]] | str:
    """The open attended manifest, or why there is none to work on."""
    found = rr.open_manifests(deps.tick.root())
    mine = [(p, d) for p, d in found if d.get(rp.REOPEN_IDLE)]
    if mine:
        return mine[-1]
    if found:
        return f"{found[-1][0].stem} is an update-night park: `ccc reboot-resume` owns it"
    return "nothing is prepared"


def status(deps: PrepareDeps) -> tuple[int, dict[str, Any]]:
    """The last look again; changes nothing."""
    got = _opened(deps)
    if isinstance(got, str):
        return 1, {"error": got}
    result = last_look(deps, *got)
    return int(result["rc"]), result


def undo(deps: PrepareDeps) -> tuple[int, dict[str, Any]]:
    """The way back without a restart: finish the book, then the same-boot resume."""
    got = _opened(deps)
    if isinstance(got, str):
        return 1, {"error": got}
    path, data = got
    relation = rp.compare_boots(data.get("boot_id"), deps.tick.boot_id())
    if relation != rp.BOOT_SAME:
        why = "the Mac has restarted since: `ccc reboot-resume` brings them back"
        if relation == rp.BOOT_UNKNOWN:
            why = rp.boot_unknown_reason(data.get("boot_id"), deps.tick.boot_id())
        return 1, {"error": why}
    try:
        if data.get("phase") != "parked" and not rp.resume_begun(data):
            rp.park(deps.park, generation=path.stem, finish_only=True)
        result = rr.resume(deps.resume, manifest=path)
    except rp.ParkBusy:
        return 1, {"error": "refused: another ccc run is parking or resuming; end it or wait"}
    except rr.NotReady as exc:
        return rr.EXIT_NOT_READY, {"error": f"not ready: {exc}; run -u again"}
    except (RuntimeError, ValueError, OSError) as exc:
        return 1, {"error": str(exc)}
    after = rp.load_manifest(path)
    done = after.get("phase") == "done"
    result.update(done=done, headless=rr.headless_lines(after))
    return 0 if done else 1, result


def _print_undo(deps: PrepareDeps, result: dict[str, Any]) -> None:
    bridge = deps.park.bridge()
    print(
        "BACK TO NORMAL" if result["done"] else "NOT FINISHED: run `ccc prepare-restart -u` again"
    )
    for m in result["manifests"]:
        if m["error"]:
            print(f"  error: {m['error']}")
        for e in m["entries"]:
            why = f" ({e['reason']})" if e.get("reason") else ""
            label = _label(bridge, str(e["session_id"]), "", "")
            print(f"  {label}: {e['resume_state']}{why}")
        print(f"  tp hold: {m.get('hold_release') or 'not released yet'}")
    for line in result["headless"]:
        print(f"  {line}")


def dry_run(deps: PrepareDeps, only: list[str]) -> tuple[int, dict[str, Any]]:
    """What a preparation would do to each session; changes nothing, reads no input box."""
    try:
        park = rp.park(deps.park, dry_run=True, reopen_idle=True, only=only)
    except (RuntimeError, ValueError, OSError) as exc:
        return 1, {"error": str(exc)}
    except BridgeError as exc:
        return 1, {"error": exc.message}
    bridge = deps.park.bridge()
    groups: dict[str, list[dict[str, str]]] = {"handoff": [], "reopen": [], "refused": []}
    lives = {s.session_id: s for s in bridge.discover()}
    for e in park["entries"]:
        sid, group, why = str(e["session_id"]), "handoff", str(e.get("activity") or "")
        if e["state"] == rp.ST_REFUSED or (
            e["state"] == rp.ST_PENDING and e.get(rp.CLOSE_BY_HAND_KEY)
        ):
            group = "refused"
            why = str(e.get("reason") if e["state"] == rp.ST_REFUSED else e[rp.CLOSE_BY_HAND_KEY])
        elif e["state"] == rp.ST_IDLE_SKIPPED:
            group, why = "reopen", str(e.get(rp.CONVERSATION_MISSING) or "")
            if why:
                group, why = "refused", f"its conversation is missing: {why}"
        elif sid in lives and _waits(lives[sid].raw_status):
            why = f"WAITS FOR YOUR ANSWER; {why}"
        label = _label(bridge, sid, str(e.get("cwd") or ""), str(e.get("tty") or ""))
        groups[group].append({"session_id": sid, "label": label, "why": why})
    return 0, {
        "dry_run": True,
        **groups,
        "strays": [] if only else deps.strays(),
        "refusals": refusals(deps),
        "update": _pending_line(deps),
    }


def _print_dry_run(result: dict[str, Any]) -> None:
    print("dry run, nothing changed")
    for key, head in (
        ("handoff", "would write a handoff, close, and come back as a new session"),
        ("reopen", "idle: would stay open and reopen after the restart"),
        ("refused", "ccc would refuse; close these yourself"),
    ):
        print(f"{head}: {len(result[key])}")
        for e in result[key]:
            print(f"  {e['label']}" + (f" ({e['why']})" if e["why"] else ""))
    for text in result["strays"]:
        print(f"would block the verdict: {text}")
    for text in result["refusals"]:
        print(f"would not start now: {text}")
    print(result["update"])
    print(NOT_REOPENED)
    print("Input boxes were not read; the tp hold was not tried.")


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def _usage(args: argparse.Namespace) -> str:
    if args.only and (args.status or args.undo):
        return "-o belongs to a preparation or -n"
    if not args.deadline > 0:
        return "-d must be positive"
    if not args.deadline < args.wait <= WAIT_MAX_MIN:
        return f"-w must be longer than -d and at most {WAIT_MAX_MIN} minutes"
    return ""


def run(args: argparse.Namespace, deps: PrepareDeps | None = None) -> int:
    """``ccc prepare-restart`` entry point."""
    problem = _usage(args)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    deps = deps or PrepareDeps()
    if args.json:
        deps.say = lambda text: print(text, file=sys.stderr)
    only = list(dict.fromkeys(args.only or ()))
    if args.dry_run:
        rc, result = dry_run(deps, only)
    elif args.status:
        rc, result = status(deps)
    elif args.undo:
        rc, result = undo(deps)
    else:
        rc, result = prepare(deps, only, args.deadline, args.wait)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    elif "error" in result:
        print(f"error: {result['error']}", file=sys.stderr)
    elif args.dry_run:
        _print_dry_run(result)
    elif args.undo:
        _print_undo(deps, result)
    else:
        _print_verdict(deps, result)
    return rc
