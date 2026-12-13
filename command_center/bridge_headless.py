#!/usr/bin/env python3
"""``ccc headless [-m SECS] [-j]`` — every account's live headless ``claude -p`` runs (tp#1431).

``ccc sessions -j`` never lists a headless run (registry ``entrypoint`` ``sdk*``): that list
is the liveness truth for send/close/answer, so a headless row there could become a
target. This verb is the separate, READ-ONLY view: for every configured account
(:func:`config.claude_config_dirs`) it reads the Claude registry files
(``<config dir>/sessions/<pid>.json``) itself — the :mod:`livestatus` sdk filter stays —
and emits each ``sdk*`` entry whose pid is alive and that is at least ``-m`` seconds old
(default 60): ``session_id``, ``pid``, ``cwd``, ``config_dir``, ``account``, ``started_at``,
``transcript`` (the ``projects/<slug>/<sid>.jsonl`` path when it exists, else null) and
``apikey``.

``apikey`` is ``{item, seat, tp, caller}`` from the API-key wrapper's live marker
(``<claude_apikey_live_dir>/<wrapper pid>.json`` ``{caller, item, pid, started, tp}``;
an optional external dependency, default ``~/.local/state/claude-apikey/live``), else
null:

* ONE ``ps -A -o pid=,ppid=`` snapshot per call (2 s timeout); a failed snapshot gives
  every run ``apikey: null``;
* the walk goes up from the run's parent, at most 12 levels, in memory, and stops at the
  first ancestor that is itself a registered claude pid (a ``claude -p`` started inside an
  interactive API-key tab must not inherit that tab's marker);
* a marker counts only when its pid is alive and its ``started`` is at most the run's
  ``started_at`` + 5 s; ``item: "plan"`` (the plan-login rerun) gives ``seat: null``;
* a missing marker directory gives null.

It never writes the ccc store (it never opens it). Envelope and exit codes:
:mod:`command_center.bridge_json`. Without ``-j``: one text line per run.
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
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import config, livestatus
from .bridge_json import EXIT_OK, BridgeError, iso, run_json, usage

__all__ = [
    "MIN_AGE_DEFAULT",
    "MIN_AGE_MAX",
    "add_parser",
    "cmd_headless",
    "headless_runs",
    "read_ps_parents",
    "seat_of",
]

#: Default and upper bound of ``-m`` (seconds a run must be old to be listed).
MIN_AGE_DEFAULT = 60
MIN_AGE_MAX = 7 * 86_400
#: The process-tree walk: at most this many ancestors above the run.
WALK_MAX = 12
#: A marker may be written at most this long after the run started (seconds).
MARKER_SLACK_SEC = 5
PS_TIMEOUT_SEC = 2.0
#: The longest seat label emitted (an unknown item is shown as itself).
SEAT_MAX = 32

#: Vault item → seat label. ``plan`` (the plan-login rerun) has no API-key seat.
_ITEM_SEATS: dict[str, str | None] = {
    "anthropic-api-sdsc": "apiwork",
    "anthropic-api-private": "apipriv",
    "plan": None,
}

#: ``{pid: ppid}`` of one ``ps`` snapshot, or ``None`` when the snapshot failed.
PsReader = Callable[[], Mapping[int, int] | None]


def read_ps_parents() -> dict[int, int] | None:
    """ONE ``ps -A -o pid=,ppid=`` snapshot as ``{pid: ppid}``; ``None`` on any failure."""
    try:
        proc = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    table: dict[int, int] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            table[int(parts[0])] = int(parts[1])
        except ValueError:
            continue
    return table or None


def seat_of(item: str | None) -> str | None:
    """The seat label of vault *item* (``plan`` and a missing item: ``None``)."""
    if not item:
        return None
    if item in _ITEM_SEATS:
        return _ITEM_SEATS[item]
    return item[:SEAT_MAX]


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, (str, float)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def _read_markers(live_dir: Path) -> dict[int, dict[str, Any]]:
    """Every readable marker under *live_dir* by its pid (``{}`` when the dir is missing)."""
    if not live_dir.is_dir():
        return {}
    out: dict[int, dict[str, Any]] = {}
    for path in live_dir.glob("*.json"):
        data = _read_json(path)
        if data is None:
            continue
        pid = _as_int(data.get("pid")) or _as_int(path.stem)
        if pid > 0:
            out[pid] = data
    return out


def _attribute(  # pylint: disable=too-many-arguments
    pid: int,
    started_ms: int,
    *,
    parents: Mapping[int, int],
    claude_pids: set[int],
    markers: Mapping[int, dict[str, Any]],
    alive: Callable[[int], bool],
) -> dict[str, Any] | None:
    """The ``apikey`` of the run *pid*: the first valid marker on its ancestor chain."""
    if not started_ms:
        return None
    current = parents.get(pid, 0)
    seen = {pid}
    for _ in range(WALK_MAX):
        if current <= 1 or current in seen or current in claude_pids:
            return None
        seen.add(current)
        marker = markers.get(current)
        if (
            marker is not None
            and alive(current)
            and _as_int(marker.get("started")) * 1000 <= started_ms + MARKER_SLACK_SEC * 1000
        ):
            item = marker.get("item")
            item = item if isinstance(item, str) and item else None
            tp = marker.get("tp")
            caller = marker.get("caller")
            return {
                "item": item,
                "seat": seat_of(item),
                "tp": tp if isinstance(tp, int) and not isinstance(tp, bool) else None,
                "caller": caller if isinstance(caller, str) else None,
            }
        current = parents.get(current, 0)
    return None


def _registry(homes: Mapping[str, Path]) -> list[tuple[str, Path, dict[str, Any]]]:
    """Every readable registry entry ``(account, config dir, raw record)`` of *homes*."""
    out: list[tuple[str, Path, dict[str, Any]]] = []
    for label, home in homes.items():
        sessions_dir = home / "sessions"
        if not sessions_dir.is_dir():
            continue
        for path in sorted(sessions_dir.glob("*.json")):
            data = _read_json(path)
            if data is not None and data.get("sessionId"):
                out.append((label, home, data))
    return out


def headless_runs(  # pylint: disable=too-many-arguments,too-many-locals
    *,
    min_age: int = MIN_AGE_DEFAULT,
    homes: Mapping[str, Path] | None = None,
    live_dir: Path | None = None,
    ps_reader: PsReader | None = None,
    alive: Callable[[int], bool] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """The ``ccc headless`` data ``{runs: [...], min_age_sec, as_of}``. Raises BridgeError.

    Every collaborator is injectable so tests never touch ``ps`` or the real registries.
    """
    if not 0 <= min_age <= MIN_AGE_MAX:
        raise usage("usage", f"-m/--min-age must be 0..{MIN_AGE_MAX} (got {min_age})")
    homes = homes if homes is not None else config.claude_config_dirs()
    if live_dir is None:
        live_dir = Path(config.load_config().claude_apikey_live_dir).expanduser()
    alive = alive or livestatus.pid_alive
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    entries = [
        (label, home, data, _as_int(data.get("pid"))) for label, home, data in _registry(homes)
    ]
    living = {pid for _, _, _, pid in entries if pid > 0 and alive(pid)}
    candidates = [
        (label, home, data, pid)
        for label, home, data, pid in entries
        if pid in living
        and str(data.get("entrypoint", "cli")).startswith("sdk")
        and now - _as_int(data.get("startedAt")) >= min_age * 1000
    ]
    parents: Mapping[int, int] | None = None
    markers: dict[int, dict[str, Any]] = {}
    if candidates:
        parents = (ps_reader or read_ps_parents)()
        markers = _read_markers(live_dir) if parents else {}
    runs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, home, data, pid in candidates:
        sid = str(data["sessionId"])
        if sid in seen:
            continue
        seen.add(sid)
        started = _as_int(data.get("startedAt"))
        cwd = str(data.get("cwd") or "")
        transcript = livestatus.find_transcript([home / "projects"], cwd, sid)
        apikey = (
            _attribute(
                pid, started, parents=parents, claude_pids=living, markers=markers, alive=alive
            )
            if parents
            else None
        )
        runs.append(
            {
                "session_id": sid,
                "pid": pid,
                "cwd": cwd,
                "config_dir": str(home),
                "account": label,
                "started_at": iso(started),
                "transcript": str(transcript) if transcript is not None else None,
                "apikey": apikey,
            }
        )
    runs.sort(key=lambda r: (r["started_at"] or "", r["session_id"]))
    return {"runs": runs, "min_age_sec": min_age, "as_of": iso(now)}


def _print_text(data: dict[str, Any]) -> None:
    """One line per run: ``sid8  pid  account  seat  tp  started_at  cwd``."""
    if not data["runs"]:
        print("(no headless runs)")
        return
    for run in data["runs"]:
        key = run["apikey"] or {}
        tp = f"tp#{key['tp']}" if key.get("tp") is not None else "-"
        print(
            f"{run['session_id'][:8]}  {run['pid']:>7}  {run['account']:<8}  "
            f"{(key.get('seat') or '-'):<8}  {tp:<8}  {run['started_at'] or '-'}  {run['cwd']}"
        )


def cmd_headless(args: argparse.Namespace) -> int:
    """``ccc headless [-m SECS] [-j]``."""

    def body() -> dict[str, Any]:
        return headless_runs(min_age=args.min_age)

    if getattr(args, "json", False):
        return run_json(body)
    try:
        data = body()
    except BridgeError as err:
        print(f"❌ {err.code}: {err.message}", file=sys.stderr)
        return err.exit_code
    _print_text(data)
    return EXIT_OK


def _secs(value: str) -> int:
    try:
        secs = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {value!r}") from exc
    if not 0 <= secs <= MIN_AGE_MAX:
        raise argparse.ArgumentTypeError(f"must be 0..{MIN_AGE_MAX} (got {secs})")
    return secs


def add_parser(sub: Any) -> None:
    """Register ``headless`` on *sub* (a :data:`bridge_cli.JSON_COMMANDS` verb)."""
    p = sub.add_parser(
        "headless",
        help="live headless `claude -p` runs of every account, with their API-key seat",
        description=(
            "Lists every live headless `claude -p` run (registry entrypoint sdk*) of every\n"
            f"configured account that is at least -m seconds old (default {MIN_AGE_DEFAULT}).\n"
            "apikey comes from the API-key wrapper's live marker on the run's process\n"
            "ancestry (claude_apikey_live_dir; null when none, the dir is missing or ps\n"
            "fails). Read-only: never writes the ccc store.\n"
            "data: {runs: [{session_id, pid, cwd, config_dir, account, started_at,\n"
            "transcript, apikey: {item, seat, tp, caller} | null}], min_age_sec, as_of}.\n"
            "Without -j: one line per run (sid8  pid  account  seat  tp  started_at  cwd)."
        ),
        epilog=(
            "examples:\n"
            "  ccc headless -j          # runs at least 60 s old\n"
            "  ccc headless -j -m 0     # every live headless run\n"
            "  ccc headless             # one text line per run"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "-m",
        "--min-age",
        type=_secs,
        default=MIN_AGE_DEFAULT,
        metavar="SECS",
        help=f"only runs at least SECS old (0..{MIN_AGE_MAX}, default {MIN_AGE_DEFAULT})",
    )
    p.add_argument(
        "-j", "--json", action="store_true", help="print the JSON envelope (schema_version 1)"
    )
    p.set_defaults(func=cmd_headless)
