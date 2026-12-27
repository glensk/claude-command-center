#!/usr/bin/env python3
"""Headless park ledger for a park generation — ``ccc update-window``'s executor census.

tp#3247 B5d, B9b. A park only asks interactive sessions; headless work (``cc-worker.py``
workers, ``tp`` dispatcher launches) checkpoints through its OWN executor. ``ccc
update-window`` keeps one ledger per park generation in the manifest (``headless``) and
updates it on every pass (:func:`checkpoint`: once the manifest is open, then polled while
the interactive park runs and by every later tick of the open generation):

* **census** — ``tp dispatch hold -s -j`` (its ``launches``: every launch leased or
  running, with its attempt and pid), ``cc-worker.py list -n -j`` (every worker with
  cc-worker's own ``reboot_candidate``, tp#3247 B9a) and the local process table (a plain
  ``tp drive -p`` child bypasses the leased executor). A worker ``absent`` is skipped (an old
  unleased row); ``unresolved`` (or a cc-worker without candidacy) is a coverage failure; a
  local drive child is an uncovered coverage failure (binding it to the checkpoint protocol
  is not this ledger's).
* **entries** — reconciled by ``(launch, attempt)`` and ``(worker, generation)``: a new
  attempt of a launch or a new worker generation is a NEW entry, the old one keeps its
  own outcome.
* **request** — ``tp dispatch reboot-checkpoint -l <launch> -g <park> -j`` and
  ``cc-worker.py reboot-checkpoint -w <worker> -g <park> -e <generation> -j``. Each JSON
  reply is parsed into the entry's ``request`` (``requested`` / ``already`` /
  ``checkpointed`` / ``skipped`` (with tp's why) / ``duplicate`` / ``reported`` /
  ``refused`` (exit code and reason) / ``unreadable``) and the manifest is saved before the
  next request. A refused or unreadable request is retried by the next pass; tp's
  ``skipped`` for a box launch routes the launch to its worker (the worker reply's
  ``launch``).
* **proof** — an entry is done only by a proven outcome (:data:`DONE_OUTCOMES`):

  - ``checkpointed_exited`` — a launch: this park listed the attempt's request in ``tp
    dispatch reboot-checkpoint -s -g <park> -j`` and the attempt's own record (``tp launch
    show <launch> -j``) ended ``requeue`` code ``reboot`` (only a persisted checkpoint is
    settled so); a worker: its ``reboot-checkpoint -s`` row for this park and generation
    carries the checkpoint. Both also need the old process's exit (the attempt's pid gone,
    a worker's host confirmed gone or no current host);
  - ``completed`` — the attempt ended on its own (any other recorded outcome), a worker
    reported or closed without a checkpoint; plus the exit;
  - ``lease_returned`` — the attempt was handed back before admission (``held``).

  tp's ``settled`` (the row moved past the attempt), an empty census, an unreadable status
  or plain disappearance never count.

Each pass writes the ledger's ``readout`` (``headless_ready``: true only when every census
read and status read of the pass succeeded, every entry is done by a proven outcome and no
coverage failure is open; ``entries``: ids, outcomes, no prompt, token or capsule content;
``coverage_failures``). An executor that is not installed is skipped (``absent``); so is tp's
census on a Mac without any tp database (:mod:`tp_database`): no launch can exist there.

A manifest with ``headless_only`` (``{"launches": [...], "workers": [...]}``, the night
drill's preflight, tp#3247 B12a) scopes the ledger to those ids: no other launch or worker
is asked, and no local drive child is counted.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import errno
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import tp_database

TP = "tp"
CC_WORKER = "cc-worker.py"
KIND_LAUNCH = "launch"
KIND_WORKER = "worker"
KIND_LOCAL = "local_drive"
#: Seconds one census, status or request call may take.
CALL_TIMEOUT_SEC = 60.0
#: Launch states the tp census lists that still own a running (or about to run) child.
_LAUNCH_LIVE = frozenset({"leased", "running"})
#: cc-worker's candidacy words (tp#3247 B9a).
CAND_LIVE, CAND_ABSENT, CAND_UNRESOLVED = "live", "absent", "unresolved"
#: The proven outcomes: the only ones that make an entry done.
DONE_CHECKPOINT = "checkpointed_exited"
DONE_COMPLETED = "completed"
DONE_LEASE_RETURN = "lease_returned"
DONE_OUTCOMES = frozenset({DONE_CHECKPOINT, DONE_COMPLETED, DONE_LEASE_RETURN})
#: tp's finish code of a reboot interruption (`tp_launches.REBOOT_CODE`).
REBOOT_CODE = "reboot"
#: Request replies after which an entry is never asked again in this park.
_ASKED_LAUNCH = frozenset({"requested", "already", "checkpointed", "skipped"})
_ASKED_WORKER = frozenset({"requested", "duplicate", "reported", "generation changed"})
#: The worker request replies that mean this park's request is on the record.
_WORKER_REQUESTED = frozenset({"requested", "duplicate"})
_DRIVE_RE = re.compile(r"(?:^|/)tp(?:\.py)?$")


def _default_run(argv: list[str]) -> tuple[int, str, str]:
    """Run *argv* (no shell): ``(exit code, stdout, stderr)``; never raises."""
    try:
        proc = subprocess.run(  # noqa: S603  # fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT_SEC,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _default_alive(pid: int) -> bool | None:
    """``True`` while *pid* exists, ``False`` once gone, ``None`` when unknowable."""
    try:
        os.kill(pid, 0)
    except OSError as exc:  # ESRCH: gone; EPERM: someone else's live process
        return {errno.ESRCH: False, errno.EPERM: True}.get(exc.errno or 0)
    except (OverflowError, ValueError):
        return None
    return True


def _default_processes() -> list[tuple[int, list[str]]] | None:
    """``(pid, argv words)`` of every local process (``ps``), ``None`` when unreadable."""
    code, out, _ = _default_run(["/bin/ps", "-axww", "-o", "pid=,command="])
    if code != 0:
        return None
    rows: list[tuple[int, list[str]]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1:]))
    return rows


@dataclass
class HeadlessDeps:
    """The side effects of the headless census and its requests (replaced in tests)."""

    which: Callable[[str], str | None] = shutil.which
    run: Callable[[list[str]], tuple[int, str, str]] = _default_run
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    alive: Callable[[int], bool | None] = _default_alive
    processes: Callable[[], list[tuple[int, list[str]]] | None] = _default_processes


def _tail(code: int, out: str, err: str) -> str:
    lines = (err or out or "").strip().splitlines()
    return lines[-1][:200] if lines else f"exit {code}"


def _json(out: str) -> Any:
    try:
        return json.loads(out)
    except ValueError:
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Census
# --------------------------------------------------------------------------- #
def _launch_rows(doc: Any) -> list[dict[str, Any]] | None:
    """The leased/running launches of ``tp dispatch hold -s -j`` (``None`` = no list)."""
    rows = doc.get("launches") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return None
    found: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = _int(row.get("id", row.get("launch_id")))
        state = str(row.get("state") or "")
        if ident is None or (state and state not in _LAUNCH_LIVE):
            continue
        found.append(
            {
                "launch": ident,
                "attempt": str(row.get("attempt_id") or ""),
                "launch_kind": row.get("kind"),
                "pid": _int(row.get("pid")),
            }
        )
    return found


def _worker_rows(doc: Any) -> list[dict[str, Any]] | None:
    """Every named worker of ``cc-worker.py list -n -j`` with its candidacy."""
    rows = doc if isinstance(doc, list) else doc.get("workers") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return None
    found: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        cand = row.get("reboot_candidate")
        found.append(
            {
                "worker": str(row["name"]),
                "generation": _int(row.get("generation")) or 1,
                "candidate": str(cand) if cand else CAND_UNRESOLVED,
                "candidate_detail": str(row.get("reboot_detail") or "")[:200]
                if cand
                else "no reboot_candidate (cc-worker predates tp#3247 B9a)",
                "protocol_state": row.get("protocol_state"),
            }
        )
    return found


def is_local_drive(argv: list[str]) -> bool:
    """A plain local ``tp drive … -p`` (headless children, no leased executor): ``tp``
    then ``drive``, a print flag, and no ``--attempt`` / ``-k`` / ``--launch``."""
    for i, word in enumerate(argv[:-1]):
        if _DRIVE_RE.search(word) and argv[i + 1] == "drive":
            rest = argv[i + 2 :]
            if any(w in ("--attempt", "--launch", "-k", "-a") for w in rest):
                return False
            return any(
                w == "--print" or (w.startswith("-") and not w.startswith("--") and "p" in w)
                for w in rest
            )
    return False


@dataclass
class _Pass:
    """One pass's reads: the executors, the census rows and its failures."""

    tp: str | None = None
    cw: str | None = None
    launches: list[dict[str, Any]] | None = None
    workers: list[dict[str, Any]] | None = None
    local: list[int] | None = None
    reads_ok: bool = True


def _census(deps: HeadlessDeps, book: dict[str, Any], failures: list[str]) -> _Pass:
    census: dict[str, str] = {}
    got = _Pass(tp=deps.which(TP), cw=deps.which(CC_WORKER))
    plan: tuple[tuple[str, str | None, list[str], Callable[[Any], Any]], ...] = (
        (KIND_LAUNCH, got.tp, ["dispatch", "hold", "-s", "-j"], _launch_rows),
        (KIND_WORKER, got.cw, ["list", "-n", "-j"], _worker_rows),
    )
    for kind, exe, argv, parse in plan:
        if not exe:
            census[kind] = "absent"
            continue
        code, out, err = deps.run([exe, *argv])
        if kind == KIND_LAUNCH and tp_database.missing(code, out, err):
            census[kind] = tp_database.MISSING
            continue
        rows = parse(_json(out)) if code == 0 else None
        if code != 0:
            census[kind] = f"failed: {_tail(code, out, err)}"
        elif rows is None:
            census[kind] = "failed: census lists no running work"
        else:
            census[kind] = f"{len(rows)} listed"
        if rows is None:
            got.reads_ok = False
            failures.append(f"{kind} census {census[kind]}")
        elif kind == KIND_LAUNCH:
            got.launches = rows
        else:
            got.workers = rows
    procs = deps.processes()
    if procs is None:
        census[KIND_LOCAL] = "failed: process table unreadable"
        got.reads_ok = False
        failures.append("local drive census failed: process table unreadable")
    else:
        got.local = sorted(pid for pid, argv in procs if is_local_drive(argv))
        census[KIND_LOCAL] = f"{len(got.local)} listed"
    book["census"] = census
    return got


# --------------------------------------------------------------------------- #
# The ledger
# --------------------------------------------------------------------------- #
def _entry(book: dict[str, Any], key: str, seed: dict[str, Any], now: str) -> dict[str, Any]:
    """The entry *key* (a new one seeded from *seed*)."""
    entries: list[dict[str, Any]] = book.setdefault("entries", [])
    for entry in entries:
        if entry.get("key") == key:
            return entry
    entry = {"key": key, **seed, "first_seen": now, "request": None, "outcome": None}
    entries.append(entry)
    return entry


def _launch_key(launch: int, attempt: str) -> str:
    return f"{KIND_LAUNCH}:{launch}:{attempt}"


def _worker_key(worker: str, generation: int) -> str:
    return f"{KIND_WORKER}:{worker}:{generation}"


def _merge_census(book: dict[str, Any], got: _Pass, now: str) -> None:
    for row in got.launches or ():
        entry = _entry(
            book, _launch_key(row["launch"], row["attempt"]), {"kind": KIND_LAUNCH, **row}, now
        )
        if row.get("pid") is not None:
            entry["pid"] = row["pid"]
    absent: set[str] = set(book.get("absent_workers") or ())
    for row in got.workers or ():
        key = _worker_key(row["worker"], row["generation"])
        known = any(e.get("key") == key for e in book.get("entries", []))
        if row["candidate"] == CAND_ABSENT and not known:
            absent.add(key)
            continue
        entry = _entry(book, key, {"kind": KIND_WORKER, "launch": None, **row}, now)
        entry.update(
            candidate=row["candidate"],
            candidate_detail=row["candidate_detail"],
            protocol_state=row["protocol_state"],
        )
    book["absent_workers"] = sorted(absent)
    for pid in got.local or ():
        _entry(book, f"{KIND_LOCAL}:{pid}", {"kind": KIND_LOCAL, "pid": pid}, now)


def _request_launch(deps: HeadlessDeps, exe: str, entry: dict[str, Any], park: str) -> None:
    code, out, err = deps.run(
        [exe, "dispatch", "reboot-checkpoint", "-l", str(entry["launch"]), "-g", park, "-j"]
    )
    doc = _json(out)
    req: dict[str, Any] = {"at": deps.now().isoformat(timespec="seconds"), "exit": code}
    if code != 0:
        why = doc.get("error") if isinstance(doc, dict) else None
        req.update(result="refused", why=str(why or _tail(code, out, err))[:200])
    elif not isinstance(doc, dict) or str(doc.get("action")) not in _ASKED_LAUNCH:
        req.update(result="unreadable", why="no request outcome in the reply")
    else:
        req["result"] = str(doc["action"])
        if doc.get("why"):
            req["why"] = str(doc["why"])[:200]
        attempt = str(doc.get("attempt") or "")
        if req["result"] != "skipped" and attempt and attempt != entry["attempt"]:
            req.update(result="attempt_changed", why=f"tp answered for attempt {attempt[:8]}")
        if req["result"] == "skipped" and "cc-worker" in str(doc.get("why") or ""):
            entry["route"] = KIND_WORKER
    entry["request"] = req


def _request_worker(deps: HeadlessDeps, exe: str, entry: dict[str, Any], park: str) -> None:
    argv = [exe, "reboot-checkpoint", "-w", entry["worker"], "-g", park]
    code, out, err = deps.run([*argv, "-e", str(entry["generation"]), "-j"])
    doc = _json(out)
    req: dict[str, Any] = {"at": deps.now().isoformat(timespec="seconds"), "exit": code}
    result = str(doc.get("result") or "") if isinstance(doc, dict) else ""
    if isinstance(doc, dict) and _int(doc.get("launch")) is not None:
        entry["launch"] = _int(doc.get("launch"))
    if code != 0:
        req.update(result="refused", why=(result or _tail(code, out, err))[:200])
        if result == "generation changed":
            req["code"] = "generation changed"
    elif not result:
        req.update(result="unreadable", why="no request outcome in the reply")
    else:
        req["result"] = result
    entry["request"] = req


def _asked(entry: dict[str, Any]) -> bool:
    req = entry.get("request") or {}
    if entry["kind"] == KIND_LAUNCH:
        return req.get("result") in _ASKED_LAUNCH or req.get("result") == "attempt_changed"
    if req.get("code") == "generation changed":
        return True
    return req.get("result") in _ASKED_WORKER


def _requests(
    deps: HeadlessDeps, book: dict[str, Any], got: _Pass, park: str, save: Callable[[], None]
) -> None:
    """Ask every open entry not asked yet (a live worker, a census launch); save after each."""
    current_launch = {_launch_key(r["launch"], r["attempt"]) for r in got.launches or ()}
    current_worker = {_worker_key(r["worker"], r["generation"]) for r in got.workers or ()}
    for entry in book.get("entries", []):
        if entry.get("outcome") in DONE_OUTCOMES or _asked(entry):
            continue
        if entry["kind"] == KIND_LAUNCH and got.tp and entry["key"] in current_launch:
            _request_launch(deps, got.tp, entry, park)
        elif (
            entry["kind"] == KIND_WORKER
            and got.cw
            and entry["key"] in current_worker
            and entry.get("candidate") == CAND_LIVE
        ):
            _request_worker(deps, got.cw, entry, park)
        else:
            continue
        save()


# --------------------------------------------------------------------------- #
# Proof
# --------------------------------------------------------------------------- #
def _status(deps: HeadlessDeps, exe: str | None, argv: list[str]) -> list[dict[str, Any]] | None:
    """The rows of a ``-s -g PARK -j`` status (``None`` = unreadable): tp wraps its list in
    ``{"park", "launches"}``, cc-worker prints it bare."""
    if not exe:
        return None
    code, out, _ = deps.run([exe, *argv])
    doc = _json(out) if code == 0 else None
    if isinstance(doc, dict):
        doc = doc.get("launches")
    if not isinstance(doc, list):
        return None
    return [row for row in doc if isinstance(row, dict)]


def _attempt_record(
    deps: HeadlessDeps, exe: str, launch: int, attempt: str
) -> dict[str, Any] | None:
    """The attempt's own record from ``tp launch show <launch> -j`` (``None``: unreadable)."""
    code, out, _ = deps.run([exe, "launch", "show", str(launch), "-j"])
    doc = _json(out) if code == 0 else None
    rows = doc.get("attempts") if isinstance(doc, dict) else None
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and str(row.get("attempt") or "") == attempt:
            return row
    return None


def _exited(deps: HeadlessDeps, pid: int | None) -> bool:
    return pid is None or deps.alive(pid) is False


def _prove_launch(
    deps: HeadlessDeps, exe: str, entry: dict[str, Any], listed: set[tuple[int, str]]
) -> tuple[str | None, str]:
    """``(proven outcome or None, detail)`` of a launch attempt."""
    if not entry["attempt"]:
        return None, "no attempt id in the census"
    found = _attempt_record(deps, exe, entry["launch"], entry["attempt"])
    if found is None:
        return None, "attempt record unreadable"
    return _launch_verdict(deps, found, entry, listed)


def _launch_verdict(
    deps: HeadlessDeps,
    found: dict[str, Any],
    entry: dict[str, Any],
    listed: set[tuple[int, str]],
) -> tuple[str | None, str]:
    """The proof of one attempt record *found* (see :func:`_prove_launch`)."""
    pid = _int(found.get("pid"))
    pid = pid if pid is not None else _int(entry.get("pid"))
    outcome = str(found.get("outcome") or "")
    if not outcome and not found.get("held"):
        return None, "attempt not finished"
    if not _exited(deps, pid):
        return None, f"attempt finished {outcome or 'held'}, pid {pid} still alive"
    if found.get("held") or outcome == "held":
        return DONE_LEASE_RETURN, "lease returned before admission"
    if outcome == "requeue" and found.get("code") == REBOOT_CODE:
        asked = (entry.get("request") or {}).get("result") in (
            "requested",
            "already",
            "checkpointed",
        )
        if asked and (entry["launch"], entry["attempt"]) in listed:
            return DONE_CHECKPOINT, "checkpoint settled for this park, process gone"
        return None, "reboot requeue without this park's request on record"
    return DONE_COMPLETED, f"attempt ended {outcome}"


def _prove_worker(
    entry: dict[str, Any], park: str, rows: dict[tuple[str, int], dict[str, Any]]
) -> tuple[str | None, str]:
    """``(proven outcome or None, detail)`` of a worker generation."""
    row = rows.get((entry["worker"], int(entry["generation"])))
    asked = (entry.get("request") or {}).get("result") in _WORKER_REQUESTED
    gone = entry.get("candidate") == CAND_ABSENT or bool(
        row and (row.get("host_gone") or row.get("reboot_candidate") == CAND_ABSENT)
    )
    if row and asked and row.get("park_generation") == park and row.get("checkpoint_status"):
        if gone:
            return DONE_CHECKPOINT, f"checkpointed {row.get('checkpoint_status')}, host gone"
        return None, "checkpointed, host not gone yet"
    states = {entry.get("protocol_state"), (row or {}).get("protocol_state")}
    if states & {"reported", "closed"} or (row or {}).get("finished"):
        if gone:
            return DONE_COMPLETED, "reported without a reboot checkpoint, host gone"
        return None, "reported, host not gone yet"
    if entry.get("candidate") == CAND_UNRESOLVED:
        return None, f"unresolved: {entry.get('candidate_detail')}"
    return None, str(
        (row or {}).get("state") or (entry.get("request") or {}).get("result") or "not asked"
    )


def _prove(
    deps: HeadlessDeps, book: dict[str, Any], got: _Pass, park: str, failures: list[str]
) -> None:
    entries = book.get("entries", [])
    open_kinds = {e["kind"] for e in entries if e.get("outcome") not in DONE_OUTCOMES}
    listed: set[tuple[int, str]] = set()
    if KIND_LAUNCH in open_kinds and got.tp:
        rows = _status(deps, got.tp, ["dispatch", "reboot-checkpoint", "-s", "-g", park, "-j"])
        if rows is None:
            got.reads_ok = False
            failures.append("launch checkpoint status unreadable")
        listed = {(_int(r.get("launch_id")) or -1, str(r.get("attempt") or "")) for r in rows or ()}
    workers: dict[tuple[str, int], dict[str, Any]] = {}
    if KIND_WORKER in open_kinds and got.cw:
        rows = _status(deps, got.cw, ["reboot-checkpoint", "-s", "-g", park, "-j"])
        if rows is None:
            got.reads_ok = False
            failures.append("worker checkpoint status unreadable")
        for row in rows or ():
            workers[(str(row.get("worker")), _int(row.get("worker_generation")) or 1)] = row
    for entry in entries:
        if entry.get("outcome") in DONE_OUTCOMES or entry["kind"] != KIND_WORKER:
            continue
        entry["outcome"], entry["detail"] = _prove_worker(entry, park, workers)
    for entry in entries:
        if entry.get("outcome") in DONE_OUTCOMES or entry["kind"] != KIND_LAUNCH:
            continue
        outcome, detail = (None, "tp not installed")
        if got.tp:
            outcome, detail = _prove_launch(deps, got.tp, entry, listed)
        if outcome is None and entry.get("route") == KIND_WORKER:
            outcome, detail = _routed(entries, entry)
        entry["outcome"], entry["detail"] = outcome, detail


def _routed(entries: list[dict[str, Any]], entry: dict[str, Any]) -> tuple[str | None, str]:
    """A box launch's outcome through the worker that carries it."""
    carriers = [
        e for e in entries if e["kind"] == KIND_WORKER and e.get("launch") == entry["launch"]
    ]
    for worker in carriers:
        if worker.get("outcome") in DONE_OUTCOMES:
            return worker["outcome"], f"via worker {worker['worker']}"
    if carriers:
        return None, f"routed to worker {carriers[-1]['worker']}: {carriers[-1].get('detail')}"
    return None, "box launch: no worker in the census carries it"


def _failures(book: dict[str, Any], failures: list[str]) -> None:
    """The open coverage failures the entries carry."""
    for entry in book.get("entries", []):
        if entry.get("outcome") in DONE_OUTCOMES:
            continue
        req = entry.get("request") or {}
        if entry["kind"] == KIND_LOCAL:
            failures.append(
                f"local tp drive -p child pid {entry['pid']}: "
                "bypasses the leased executor, uncovered"
            )
        elif entry["kind"] == KIND_WORKER and entry.get("candidate") == CAND_UNRESOLVED:
            failures.append(f"worker {entry['worker']} unresolved: {entry.get('candidate_detail')}")
        elif req.get("result") in ("refused", "unreadable"):
            failures.append(f"{entry['key']} checkpoint request {req['result']}: {req.get('why')}")
        elif entry["kind"] == KIND_LAUNCH and str(entry.get("detail", "")).startswith("box launch"):
            failures.append(f"launch {entry['launch']}: {entry['detail']}")
        elif (
            entry["kind"] == KIND_LAUNCH
            and req.get("result") == "skipped"
            and not entry.get("route")
        ):
            failures.append(f"launch {entry['launch']} skipped by tp: {req.get('why')}")


def _ident(entry: dict[str, Any]) -> dict[str, Any]:
    if entry["kind"] == KIND_LAUNCH:
        return {"launch": entry["launch"], "attempt": entry["attempt"]}
    if entry["kind"] == KIND_WORKER:
        return {"worker": entry["worker"], "generation": entry["generation"]}
    return {"pid": entry["pid"]}


def readout(book: dict[str, Any], park: str, reads_ok: bool, failures: list[str]) -> dict[str, Any]:
    """The per-generation readout: ids, outcomes and coverage failures only."""
    entries = [
        {
            "kind": e["kind"],
            **_ident(e),
            "request": (e.get("request") or {}).get("result"),
            "outcome": e.get("outcome"),
            "detail": e.get("detail"),
            "done": e.get("outcome") in DONE_OUTCOMES,
        }
        for e in book.get("entries", [])
    ]
    ready = reads_ok and not failures and all(e["done"] for e in entries)
    return {
        "generation": park,
        "headless_ready": ready,
        "census": dict(book.get("census") or {}),
        "entries": entries,
        "coverage_failures": list(failures),
    }


def _scope(got: _Pass, only: Any) -> None:
    """A scoped ledger (the manifest's ``headless_only``, the night drill's preflight,
    tp#3247 B12a): only the named launches and workers are entries; no local drive child.
    Missing or ``null`` = every census row; any other shape fails closed (nothing)."""
    if only is None:
        return
    launches = set(only.get("launches") or ()) if isinstance(only, dict) else set()
    workers = set(only.get("workers") or ()) if isinstance(only, dict) else set()
    if got.launches is not None:
        got.launches = [r for r in got.launches if r["launch"] in launches]
    if got.workers is not None:
        got.workers = [r for r in got.workers if r["worker"] in workers]
    if got.local is not None:
        got.local = []


def checkpoint(
    deps: HeadlessDeps,
    data: dict[str, Any],
    generation: str,
    save: Callable[[], None] | None = None,
    *,
    ask: bool = True,
) -> list[str]:
    """One ledger pass for park *generation*: census, request, prove, readout.

    Mutates ``data["headless"]``; *save* persists the manifest after every request (the
    caller saves once more after the pass). Returns the coverage failures of this pass.
    *ask* ``False`` only reads: work not asked yet stays unasked (and not ready).
    """
    book = data.setdefault("headless", {})
    book.pop("requests", None)  # the B5d list, superseded by the entries
    book.setdefault("entries", [])
    failures: list[str] = []
    now = deps.now().isoformat(timespec="seconds")
    got = _census(deps, book, failures)
    _scope(got, data.get("headless_only"))
    _merge_census(book, got, now)
    if ask:
        _requests(deps, book, got, generation, save or (lambda: None))
    _prove(deps, book, got, generation, failures)
    _failures(book, failures)
    book["polled_at"] = now
    book["readout"] = readout(book, generation, got.reads_ok, failures)
    return failures


# --------------------------------------------------------------------------- #
# After the hold is released (attended restart)
# --------------------------------------------------------------------------- #
#: What became of a headless entry once the park is over.
REC_DONE = "finished"
REC_RECOVERED = "recovered"
REC_OWNER = "owner"
REC_OPEN = "open"


def recover_command(worker: str, park: str) -> str:
    """The one line with which the user starts a checkpointed *worker* again."""
    return shlex.join([CC_WORKER, "reboot-checkpoint", "-r", "-w", worker, "-g", park])


def _worker_owners(deps: HeadlessDeps, exe: str, sessions: list[str]) -> dict[str, Any] | None:
    """``{worker: owner session or None}`` among *sessions* (``None``: unreadable)."""
    code, out, _ = deps.run([exe, "list", "-n", "-j", "-O", ",".join(sessions)])
    rows = _json(out) if code == 0 else None
    if not isinstance(rows, list):
        return None
    return {str(r["name"]): r.get("owner_session") for r in rows if isinstance(r, dict)}


def recover(  # pylint: disable=too-many-locals  # the reads, then one verdict per entry
    deps: HeadlessDeps,
    data: dict[str, Any],
    park: str,
    owners: dict[str, str],
    waiting: dict[str, str],
) -> list[dict[str, Any]]:
    """What became of every ledger entry of *park*. Only reads: nothing is started.

    *owners* maps each session that goes on by itself (a successor, or an old session left
    running) to its park entry: its workers are its own business. *waiting* maps each old
    session whose handoff waits for its start line to that transfer. A checkpointed worker
    without a running owner stays open, named with its command (:func:`recover_command`),
    behind the handoff its owner waits for; one that has a next generation by now is
    ``recovered``. A dispatch launch or worker is requeued by its checkpoint and runs again
    only through the dispatcher.
    """
    entries = (data.get("headless") or {}).get("entries") or []
    exe = deps.which(CC_WORKER)
    workers = [e for e in entries if e["kind"] == KIND_WORKER]
    sessions = sorted({*owners, *(str(e.get("session_id")) for e in data.get("entries", []))})
    known: dict[str, Any] | None = None
    overseers: dict[str, str] = {}
    successors: dict[str, str] = {}
    if exe and any(e.get("outcome") == DONE_CHECKPOINT for e in workers):
        known = _worker_owners(deps, exe, sessions) if sessions else {}
        rows = _status(deps, exe, ["reboot-checkpoint", "-s", "-g", park, "-j"])
        overseers = {str(r.get("worker")): str(r.get("overseer") or "") for r in rows or ()}
        successors = {str(r.get("worker")): str(r.get("superseded_by") or "") for r in rows or ()}
    found: list[dict[str, Any]] = []
    for entry in entries:
        owner, state = "", REC_OPEN
        why = f"not proven done: {entry.get('detail') or '-'}"
        if entry.get("outcome") in (DONE_COMPLETED, DONE_LEASE_RETURN):
            state, why = REC_DONE, str(entry.get("detail") or entry["outcome"])
        elif entry["kind"] == KIND_LOCAL:
            why = "a local tp drive: start it again by hand"
        elif entry.get("outcome") == DONE_CHECKPOINT and entry["kind"] == KIND_LAUNCH:
            owner, why = "dispatcher", "requeued: runs again only through the tp dispatcher"
        elif entry.get("outcome") == DONE_CHECKPOINT:
            name = str(entry["worker"])
            session = (known or {}).get(name)
            if overseers.get(name) == "dispatch":
                owner, why = "dispatcher", "requeued: runs again only through the tp dispatcher"
            elif known is None or not overseers.get(name) or not exe:
                why = "its owner could not be read: not started"
            elif session in owners:
                owner, state, why = str(session), REC_OWNER, "left to its owner session"
            elif successors.get(name):
                owner, state = str(session or ""), REC_RECOVERED
                why = f"started again as {successors[name]}"
            else:
                owner = str(session or "")
                why = f"not started: {recover_command(name, park)}"
                if owner in waiting:
                    why = f"waits for handoff {waiting[owner]}, {why}"
        found.append(
            {"kind": entry["kind"], **_ident(entry), "owner": owner, "state": state, "detail": why}
        )
    return found
