"""Headless checkpoints for a park generation — ``ccc update-window``'s executor census.

tp#3247 B5d. A park only asks interactive sessions; headless work (``cc-worker.py``
workers, ``tp`` dispatcher launches) checkpoints through its OWN executor. At park time
``ccc update-window`` takes a census and asks each executor once per item:

* **census** — ``tp dispatch hold -s -j`` (its ``launches`` list: every launch leased or
  running) and ``cc-worker.py list -n -j`` (every worker generation not stopped);
* **request** — ``tp dispatch reboot-checkpoint -l <launch> -g <generation> -j`` and
  ``cc-worker.py reboot-checkpoint -w <worker> -g <generation> -j``.

Each census item and its request outcome is recorded in the manifest under ``headless``
(``requests``: kind, id, at, ok, result). An item already requested ``ok`` is never asked
again; a failed request is retried by the next park pass of the same generation. An
executor that is not installed is skipped (``absent``); a census that fails, or a request
that fails, is a *coverage failure* (returned, and logged by the tick).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

TP = "tp"
CC_WORKER = "cc-worker.py"
KIND_LAUNCH = "launch"
KIND_WORKER = "worker"
#: Seconds one census or request call may take.
CALL_TIMEOUT_SEC = 60.0
#: Worker runtime / protocol states that mean nothing is running any more.
_WORKER_DONE_RUNTIME = frozenset({"stopped"})
_WORKER_DONE_PROTOCOL = frozenset({"reported", "closed"})
#: Launch states the tp census lists that still own a running (or about to run) child.
_LAUNCH_LIVE = frozenset({"leased", "running"})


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


@dataclass
class HeadlessDeps:
    """The side effects of the headless census and its requests (replaced in tests)."""

    which: Callable[[str], str | None] = shutil.which
    run: Callable[[list[str]], tuple[int, str, str]] = _default_run
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def _tail(code: int, out: str, err: str) -> str:
    lines = (err or out or "").strip().splitlines()
    return lines[-1][:200] if lines else f"exit {code}"


def _launches(doc: Any) -> list[str] | None:
    """The leased/running launch ids of ``tp dispatch hold -s -j`` (``None`` = no list)."""
    rows = doc.get("launches") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return None
    ids: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = row.get("id", row.get("launch_id"))
        state = str(row.get("state") or "")
        if ident is not None and (not state or state in _LAUNCH_LIVE):
            ids.append(str(ident))
    return ids


def _workers(doc: Any) -> list[str] | None:
    """The names of running worker generations in ``cc-worker.py list -n -j``."""
    rows = doc if isinstance(doc, list) else doc.get("workers") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return None
    names: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        if str(row.get("runtime_state") or "") in _WORKER_DONE_RUNTIME:
            continue
        if str(row.get("protocol_state") or "") in _WORKER_DONE_PROTOCOL:
            continue
        names.append(str(row["name"]))
    return names


def _census_one(
    deps: HeadlessDeps,
    exe_name: str,
    argv: list[str],
    parse: Callable[[Any], list[str] | None],
) -> tuple[str | None, list[str], str]:
    """One executor's census → ``(exe path or None, ids, detail)``; detail starts with
    ``failed:`` on a probe failure."""
    exe = deps.which(exe_name)
    if not exe:
        return None, [], "absent"
    code, out, err = deps.run([exe, *argv])
    if code != 0:
        return exe, [], f"failed: {_tail(code, out, err)}"
    try:
        doc = json.loads(out)
    except ValueError:
        return exe, [], "failed: census printed no JSON"
    ids = parse(doc)
    if ids is None:
        return exe, [], "failed: census lists no running work"
    return exe, ids, f"{len(ids)} running"


def checkpoint(deps: HeadlessDeps, data: dict[str, Any], generation: str) -> list[str]:
    """Census and request every headless item of *generation*; mutates ``data["headless"]``.

    Returns the coverage failures of this pass (census probes and failed requests).
    """
    book = data.setdefault("headless", {"census": {}, "requests": []})
    book.setdefault("census", {})
    requests: list[dict[str, Any]] = book.setdefault("requests", [])
    failures: list[str] = []
    plan = (
        (KIND_LAUNCH, TP, ["dispatch", "hold", "-s", "-j"], _launches),
        (KIND_WORKER, CC_WORKER, ["list", "-n", "-j"], _workers),
    )
    for kind, exe_name, census_argv, parse in plan:
        exe, ids, detail = _census_one(deps, exe_name, census_argv, parse)
        book["census"][kind] = detail
        if detail.startswith("failed:"):
            failures.append(f"{kind} census {detail}")
        if not exe:
            continue
        for ident in ids:
            done = [r for r in requests if r["kind"] == kind and r["id"] == ident]
            if any(r.get("ok") for r in done):
                continue
            if kind == KIND_LAUNCH:
                argv = [exe, "dispatch", "reboot-checkpoint", "-l", ident]
            else:
                argv = [exe, "reboot-checkpoint", "-w", ident]
            code, out, err = deps.run([*argv, "-g", generation, "-j"])
            row: dict[str, Any] = {
                "kind": kind,
                "id": ident,
                "at": deps.now().isoformat(timespec="seconds"),
                "ok": code == 0,
                "result": "requested" if code == 0 else _tail(code, out, err),
            }
            if done:
                done[0].update(row)
            else:
                requests.append(row)
            if code != 0:
                failures.append(f"{kind} {ident} checkpoint request failed: {row['result']}")
    return failures
