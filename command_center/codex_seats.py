#!/usr/bin/env python3
"""The Codex seat rows on file, for a reader that does not want to start Python.

``codex-in-claude seats`` alone works the rows out (:func:`quota.codex_report`, the same code
``ccc quota`` answers with) and writes ``<app home>/codex-seats.json`` (mode 0600)::

    {"version", "rules", "made_at", "good_until",
     "surroundings": {"home", "app_home", "codex_config", "zone"},
     "made_from": {"files":    {kind: {path: [dev, ino, size, mtime_ns, ctime_ns] | null}},
                   "homes":    {path: [dev, ino] | null},
                   "sessions": {folder: {relative path: [the five numbers]} | null},
                   "cooldowns": {provider id: the entry as stored}},
     "rows": [the Codex objects of ``providers``], "report": {the Codex keys of ``ccc quota -j``}}

``null`` is a file looked for and not found. The rows hold only while ALL of this is so:

* ``version`` and ``rules`` are the reader's own, the surroundings are the same, and neither
  ``$CODEX_HOME``, ``$CODEX_IN_CLAUDE_CONFIG`` nor ``$TZ`` names anything but the default;
* ``made_at <= now < good_until`` (whole seconds). ``good_until`` is the first moment the clock
  alone changes an answer, :data:`MAX_AGE_SEC` at most; a clock set back is before ``made_at``;
* every stamp is unchanged, every list of sessions has the same members, and the Codex entries
  of ``cooldowns.json`` are equal (the others in it may change).

Texts and ages are as of ``made_at`` (:data:`AGES`). The program's own source files are among
the inputs, so a changed rule ends the rows by itself. Left out on purpose: the rollout
evidence manifest, a cache whose entries are checked against the files listed here.

When in doubt nothing is written: an input that changed during the work, one that cannot be
read, settings that cannot be parsed. :func:`after_answer` notes for each ``ccc quota``
question that needs Codex rows whether the kept ones would have held (``seats -c``).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=cyclic-import  # quota and the runner import this one only in a call
import atexit
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from . import codex_ledger, codex_rollout, config, quota, seat_rota, usage, usagecache

if TYPE_CHECKING:
    import argparse

VERSION = 1  # the form of the file
RULES = 1  # what makes the rows hold; a reader that knows other rules must not use them
MAX_AGE_SEC = 300
FILE_NAME = "codex-seats.json"
ASKED_DIR = "codex-seats-asked"
ASKED_KEEP_DAYS = 14
OFF_ENV = "CCC_NO_SEAT_ROWS"
#: Keys that are ages, or texts that may hold one: as of ``made_at``, not of the question.
#: ``captured_at`` belongs to them only in a row the rota blocks (it is the time of asking).
AGES = ("age_s", "reason", "rank_reason", "skip_reason", "note")

Stamp = list[int]


class DoubtError(RuntimeError):
    """The rows cannot be vouched for; the message names the kind of input, never a path."""


def rows_path() -> Path:
    """Where the rows are kept."""
    return config.app_home() / FILE_NAME


# ── what the rows are made from ──────────────────────────────────────────────


def _stat(path: str) -> os.stat_result | None:
    """*path*'s stat, ``None`` when there is no such file; any other trouble is a doubt."""
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise DoubtError("unreadable") from exc


def _stamp(st: os.stat_result) -> Stamp:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _stamp_of(path: str) -> Stamp | None:
    st = _stat(path)
    return None if st is None else _stamp(st)


def _identity_of(path: str) -> Stamp | None:
    """Which folder *path* leads to, whatever is written inside it."""
    st = _stat(path)
    return None if st is None else [st.st_dev, st.st_ino]


def _sessions(root: str) -> dict[str, Stamp] | None:
    """Every rollout file below *root*, listed anew; ``None`` when there is no such folder."""
    if _stat(root) is None:
        return None
    found: dict[str, Stamp] = {}
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.name.startswith("rollout-") and entry.name.endswith(".jsonl"):
                        found[os.path.relpath(entry.path, root)] = _stamp(os.stat(entry.path))
        except OSError as exc:
            raise DoubtError("sessions") from exc
    return found


def _codex_cooldowns() -> dict[str, Any]:
    """The Codex entries of the cooldown store as stored, run out or not."""
    try:
        data = json.loads(
            (config.app_home() / quota._COOLDOWNS_NAME).read_text(encoding="utf-8")  # noqa: SLF001
        )
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise DoubtError("cooldowns") from exc
    entries = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {pid: entry for pid, entry in entries.items() if pid.partition(":")[0] == "codex"}


def _looked_at(homes: list[Path]) -> dict[str, list[str]]:
    """Every single file an answer hangs on, by kind, there or not."""
    from . import codex_in_claude  # pylint: disable=import-outside-toplevel  # cycle

    code = (codex_in_claude, codex_ledger, codex_rollout, config, quota, seat_rota, usage)
    return {
        "settings": [str(config.config_path())],
        "codex_settings": [str(codex_in_claude.config_path())],
        "live_figures": [str(usage._codex_usage_path(seat)) for seat in homes],  # noqa: SLF001
        "login": [str(seat.expanduser() / "auth.json") for seat in homes],
        "attempts": [str(quota._seat_attempts_path())],  # noqa: SLF001
        "canaries": [str(quota._refusal_canaries_path())],  # noqa: SLF001
        "run_ledger": [str(codex_ledger.ledger_path())],
        "zone": ["/etc/localtime"],
        "code": [str(mod.__file__) for mod in (*code, usagecache)] + [__file__],
    }


def made_from() -> dict[str, Any]:
    """The state of every input right now. Raises :class:`DoubtError` when one is unreadable."""
    homes = list(quota._canonical_codex_homes().values())  # noqa: SLF001
    looked_at = _looked_at(homes)
    files = {kind: {path: _stamp_of(path) for path in paths} for kind, paths in looked_at.items()}
    for kind, stamps in files.items():
        for path, stamp in stamps.items():
            if stamp is not None and not os.access(path, os.R_OK):
                raise DoubtError(kind)
    return {
        "files": files,
        "homes": {str(seat): _identity_of(str(seat)) for seat in homes},
        "sessions": {(root := str(seat / "sessions")): _sessions(root) for seat in homes},
        "cooldowns": _codex_cooldowns(),
    }


def _surroundings() -> dict[str, str]:
    from . import codex_in_claude  # pylint: disable=import-outside-toplevel  # cycle

    return {
        "home": str(Path.home()),
        "app_home": str(config.app_home()),
        "codex_config": str(codex_in_claude.config_path()),
        "zone": os.path.realpath("/etc/localtime"),
    }


def _elsewhere() -> bool:
    """True when the caller's surroundings name another login, settings file or zone."""
    named = {
        "CODEX_HOME": Path.home() / ".codex",
        "CODEX_IN_CLAUDE_CONFIG": Path.home() / ".config" / "codex-in-claude" / "config.json",
    }
    for name, default in named.items():
        value = os.environ.get(name)
        if value and os.path.realpath(Path(value).expanduser()) != os.path.realpath(default):
            return True
    return bool(os.environ.get("TZ"))


# ── until when the rows hold ─────────────────────────────────────────────────


def _clock_moments(now: int, cooldowns: dict[str, Any], runs: list[dict[str, Any]]) -> list[int]:
    """Every second at which the clock alone may change an answer, passed ones included."""
    moments = [int(entry.get("blocked_until") or 0) for entry in cooldowns.values()]
    for label, home in quota._canonical_codex_homes().items():  # noqa: SLF001
        snap, _windows, _live = quota._seat_evidence(home, now)  # noqa: SLF001
        if snap is not None:
            for window, stale_after in (
                (snap.five_hour, quota._SESSION_STALE_AFTER_SEC),  # noqa: SLF001
                (snap.seven_day, quota._WEEK_STALE_AFTER_SEC),  # noqa: SLF001
            ):
                if window is not None:
                    moments += [window.resets_at, snap.captured_at + stale_after + 1]
            if snap.five_hour is not None:
                moments.append(snap.five_hour.resets_at - quota._SESSION_SOON_SEC)  # noqa: SLF001
            observed = snap.blocked_at or snap.captured_at
            moments.append(observed + quota._REFUSAL_RECHECK_SEC + 1)  # noqa: SLF001
        pid = "codex" if label == "default" else f"codex:{label}"
        attempt = quota.read_seat_attempts().get(pid, 0)
        moments.append(attempt + quota._PROBE_INTERVAL_SEC + 1)  # noqa: SLF001
    for spec in quota._rota_specs()[0].values():  # noqa: SLF001
        state = quota._rota_state(spec, "", now)  # noqa: SLF001
        if state is None:
            raise DoubtError("rota")
        week_end = state.week_end_exclusive
        moments.append(seat_rota._week_epoch(week_end, ZoneInfo(spec.zone)))  # noqa: SLF001
    for run in runs:  # the 24 h count of a seat's runs
        moments.append(codex_ledger.row_epoch(run) + 86_400 + 1)
    # The local day: last day of the account pin, a renewal date that passes.
    tomorrow = datetime.fromtimestamp(now).date() + timedelta(days=1)
    moments.append(int(datetime.combine(tomorrow, datetime.min.time()).timestamp()))
    return moments


def work_out(now: int | None = None) -> dict[str, Any]:
    """The whole document for *now*. Raises :class:`DoubtError` when it cannot be vouched for."""
    now = int(time.time()) if now is None else now
    config.invalidate_config_cache()
    usage._codex_cache.clear()  # noqa: SLF001
    usage._codex_email_cache.clear()  # noqa: SLF001
    before = made_from()
    if not config.load_config().loaded_from_disk:
        raise DoubtError("settings")
    runs = [run for run in codex_ledger.read_runs() if codex_ledger.provider_of(run) == "codex"]
    rows, report = quota.codex_report(
        now, quota.read_cooldowns(now), summary=codex_ledger.summarize_seat_models(runs, now)
    )
    moments = _clock_moments(now, before["cooldowns"], runs)
    return {
        "version": VERSION,
        "rules": RULES,
        "made_at": now,
        "good_until": min([now + MAX_AGE_SEC, *(at for at in moments if at > now)]),
        "surroundings": _surroundings(),
        "made_from": before,
        "rows": [quota._provider_dict(row) for row in rows],  # noqa: SLF001
        "report": report,
    }


def judge(doc: object, now: int) -> str:  # pylint: disable=too-many-return-statements
    """Why the kept *doc* does not answer a question at *now*; ``""`` when it does."""
    if not isinstance(doc, dict):
        return "missing"
    if doc.get("version") != VERSION or doc.get("rules") != RULES:
        return "version"
    if _elsewhere() or doc.get("surroundings") != _surroundings():
        return "surroundings"
    try:
        if now < int(doc["made_at"]):
            return "clock_back"
        if now >= int(doc["good_until"]):
            return "time"
        kept = doc["made_from"]
        for kind, stamps in kept["files"].items():
            if any(_stamp_of(path) != stamp for path, stamp in stamps.items()):
                return str(kind)
        if any(_identity_of(path) != stamp for path, stamp in kept["homes"].items()):
            return "homes"
        if kept["cooldowns"] != _codex_cooldowns():
            return "cooldowns"
        if any(_sessions(root) != files for root, files in kept["sessions"].items()):
            return "sessions"
    except DoubtError as exc:
        return str(exc)
    except (AttributeError, KeyError, TypeError, ValueError):
        return "damaged"
    return ""


def read() -> Any:
    """The kept document, ``None`` when there is none or it is no JSON."""
    try:
        return json.loads(rows_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write(doc: dict[str, Any]) -> None:
    """Keep *doc*, unless an input or the clock has moved since it was worked out."""
    if why := judge(doc, int(time.time())):
        raise DoubtError(why)
    usagecache._atomic_write_json(rows_path(), doc)  # noqa: SLF001  # mode 0600 by mkstemp


@contextlib.contextmanager
def _alone() -> Iterator[bool]:
    """Hold the writer's lock without waiting; False when another writer has it."""
    fd = os.open(rows_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


# ── who starts it, and the count ─────────────────────────────────────────────


def start() -> None:
    """Have the rows worked out anew in a process of its own; never waits, never fails."""
    if os.environ.get(OFF_ENV) == "1" or os.environ.get("CODEX_IN_CLAUDE_CONFIG"):
        return
    with contextlib.suppress(Exception):
        homes = quota._canonical_codex_homes().values()  # noqa: SLF001
        if not any(home.is_dir() for home in homes):
            return  # no Codex on this machine
    # $CODEX_HOME and $TZ are the caller's; the rows are always those of the defaults.
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "TZ")}
    run = "from command_center.codex_in_claude import main; raise SystemExit(main(['seats','-k']))"
    with contextlib.suppress(OSError):
        subprocess.Popen(  # pylint: disable=consider-using-with  # left to itself on purpose
            [sys.executable, "-P", "-c", run],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=env,
            start_new_session=True,
        )


def after_answer(args: argparse.Namespace) -> None:
    """``ccc quota`` is answering *args*: once it has, note the question and start the writer.

    Only a question that needs Codex rows counts: the report, its JSON, ``-p codex…``.
    """
    if os.environ.get(OFF_ENV) == "1":
        return
    if args.provider:
        if quota.canonical_id(args.provider).partition(":")[0] != "codex":
            return
        form = "provider"
    elif args.best:
        return
    else:
        form = "json" if args.json else "table"
    handed = "model" if args.model else "refresh" if args.refresh else ""
    atexit.register(_after_answer, form, handed)


def _after_answer(form: str, handed: str) -> None:
    """Runs at exit, when the answer is out."""
    try:
        now = int(time.time())
        why = handed or judge(read(), now)
        _note(now, form, why)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        why = "error"  # never into the caller's answer or exit code
    if why and why not in ("model", "surroundings"):
        start()


def _asked_dir() -> Path:
    return config.app_home() / ASKED_DIR


def _note(now: int, form: str, why: str) -> None:
    """One line per question: when, which form, whether the kept rows held, why not."""
    folder = _asked_dir()
    path = folder / f"{datetime.fromtimestamp(now).date().isoformat()}.jsonl"
    if not path.exists():
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in sorted(folder.glob("*.jsonl"))[: -(ASKED_KEEP_DAYS - 1)]:
            old.unlink(missing_ok=True)
    line = json.dumps({"t": now, "form": form, "good": not why, "why": why}) + "\n"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


def count(days: int, now: int | None = None) -> dict[str, Any]:
    """The questions of the last *days* × 24 h and the share the kept rows would have answered."""
    since = (int(time.time()) if now is None else now) - days * 86_400
    asked: Counter[str] = Counter()
    good: Counter[str] = Counter()
    why: Counter[str] = Counter()
    for path in sorted(_asked_dir().glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if int(row["t"]) < since:
                    continue
                asked[str(row["form"])] += 1
                if row["good"] is True:
                    good[str(row["form"])] += 1
                else:
                    why[str(row["why"])] += 1
            except (KeyError, TypeError, ValueError):
                continue  # a torn line is no question
    total = asked.total()
    return {
        "days": days,
        "questions": total,
        "answered": good.total(),
        "share": round(good.total() / total, 3) if total else None,
        "forms": {form: {"questions": n, "answered": good[form]} for form, n in asked.items()},
        "why_not": dict(why.most_common()),
    }


def command(args: argparse.Namespace) -> int:
    """``codex-in-claude seats``: 0 also when nothing is written, and it says why."""
    if args.count:
        figures = count(max(1, args.days))
        if args.json:
            print(json.dumps(figures, indent=2))
        else:
            share = "-" if figures["share"] is None else f"{figures['share']:.0%}"
            print(f"{figures['answered']} of {figures['questions']} questions ({share})")
            for why, number in figures["why_not"].items():
                print(f"  {number:5d}  {why}")
        return 0
    if args.keep:
        os.nice(10)
    doc: dict[str, Any] | None = None
    kept, why = False, ""
    rows_path().parent.mkdir(parents=True, exist_ok=True)
    with _alone() as alone:
        if args.keep and (not alone or not judge(read(), int(time.time()))):
            return 0
        try:
            doc = work_out()
            if not alone:
                raise DoubtError("another writer is at work")
            write(doc)
            kept = True
        except DoubtError as exc:
            why = str(exc)
    if args.json:
        print(json.dumps({**(doc or {}), "kept": kept, "why_not": why}, indent=2))
    elif kept and doc is not None:
        print(f"kept for {doc['good_until'] - doc['made_at']} s: {rows_path()}")
    else:
        print(f"nothing written: {why}")
    return 0
