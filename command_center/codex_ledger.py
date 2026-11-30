#!/usr/bin/env python3
"""The Codex run ledger: one JSON line per PHYSICAL attempt the runner made.

Every direct Codex call in ccc goes through
:func:`command_center.codex_in_claude.run_with_fallback` (``run`` and ``delegate``), and until
2026-09-21 that
single entrance recorded nothing durable about what it launched: the seat-attempts file
keeps ONE timestamp per seat (the round-robin's input), and with ``codex_usage`` on the run
is ``--ephemeral``, so not even a rollout file survives. The question "did this Mac spend
the shared seat at 10:33?" was answerable only from file mtimes and a poller log.

This module is that record. ``<app_home>/codex-runs.jsonl`` gets one line per attempt that
physically reached ``codex`` — a skipped seat (``skipped:*``) is not spend and is not
written — carrying the seat, the oracle id, the caller's ``-p`` purpose, the outcome, the
wall time, the model/effort, the prompt size, the token usage codex reported and where the
call came from (cwd, the Claude session). Two consumers read it: ``ccc quota`` (each Codex
row's ``last_run`` and the table's ``last run … ago`` note) and ``ai logs`` (ai.py),
which merges these rows under the seat names it already prints (``codex-work``,
``codex-de``) so the ledger is the answer to "was it us" from now on.

Since the same day the file is also the ledger of headless ``claude -p`` turns an EXTERNAL
caller wants next to its Codex ones — the sdsc-automations checker pair judges every
ticket command with Opus AND Codex, and ``ai logs`` showed only the Codex half. Such a
caller appends through ``ccc record-run`` (:func:`validate_row` + :func:`append_rows`),
one JSON object per physical attempt, with ``provider`` naming the family (``codex`` |
``claude``; a row without the key is a Codex row written before the field existed) and
``note`` carrying its context (``#255`` — the ticket). The FILE NAME stays
``codex-runs.jsonl`` on purpose: a long-lived older runner process may still append to
it, and a rename would split the history across two files.

Since 2026-09-23 (tp#392, the one-ladder plan) every other provider family a routed
caller spends — ``agy``, ``opencode``, ``copilot``, ``gemini``, ``openai``, ``anthropic`` —
may file its rows here too, and two optional keys say WHO and WHICH:

* ``attempt_id`` — the identity of ONE physical attempt, unique across the whole ledger
  (a fresh ``uuid4().hex`` unless the writer brings its own). ``id`` is NOT that: it is the
  seat's oracle id (``codex:private``) and repeats on every line of the seat. A caller that
  logs its own row lists the ``attempt_id`` values it caused (``run -j`` returns them as
  ``attempt_ids``), and ``ai logs`` hides a ledger line only when such a row names it.
  Lines written before the key existed have none and are never hidden.
* ``caller`` — who asked (``run -X``: ``ai.py:<attempt>``), sanitized like ``note``.

Since 2026-11-21 (tp#2500) a row the RUNNER wrote says so: ``source = "runner"``, and a
physical attempt that produced a reply carries ``reply_sha256``, the sha256 of the bytes its
run log stores as ``reply.txt`` (:func:`command_center.codex_runlog.reply_digest`).
``ccc record-run`` refuses both keys, so a hand-appended row never carries provenance;
:func:`verify_provenance` (``codex-in-claude provenance -a ID``) re-hashes the stored reply
against the runner row.

Since 2026-11-25 (tp#2672 B3) a Codex DEBATE is identified too. Each attempt of a round
started with ``codex-in-claude run -D <debate_id> -R <round>`` carries ``debate_id`` and
``debate_round``, and the debate driver closes a debate with ONE marker row appended
through ``ccc record-run`` (:data:`MARKER_PURPOSE`, :func:`is_marker`): ``provider
codex``, ``seat`` = ``start_seat``, ``purpose "marker"``, ``outcome "debate_closed"``,
``ok true``, ``ms 0``, plus ``debate_id``, ``round_numbers`` (the sorted unique rounds
that ran), ``start_seat`` and ``final_seat``. A marker is no attempt:
:func:`read_runs` hides it unless asked (``include_markers=True``), and a second marker
for the same ``debate_id`` is a no-op (:func:`append_rows`), so a repeated close writes one.

Append-only, best-effort, never raises into the runner: a ledger that cannot be written
is a missing measurement, not a failed Codex call. Timestamps are local ISO seconds with
the UTC offset — the same spelling ai.py's own ``calls-*.jsonl`` uses, so the two sort
together as strings.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import contextlib
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import codex_runlog, config

if TYPE_CHECKING:
    from .codex_in_claude import RunResult

LEDGER_NAME = "codex-runs.jsonl"

#: Attempts written per line at most: ``error_message`` is the runner's prose and is
#: capped so one stack trace cannot turn the ledger into a log file.
_ERROR_CHARS = 240

#: The caller's context note (``#255``) is one short label, never a paragraph.
NOTE_CHARS = 120

#: The ``job`` label (a launchd label or ``AI_JOB``) is short too.
JOB_CHARS = 80

#: Provider families a row may name; a row without ``provider`` is ``codex`` (written
#: before the field existed).
PROVIDERS = ("codex", "claude", "agy", "opencode", "copilot", "gemini", "openai", "anthropic")

#: ``ccc record-run`` input contract: a row must carry these, with these types.
SCHEMA_VERSION = 1
_REQUIRED: dict[str, type | tuple[type, ...]] = {
    "provider": str,
    "seat": str,
    "purpose": str,
    "outcome": str,
    "ok": bool,
    "ms": int,
}
_OPTIONAL: dict[str, type | tuple[type, ...]] = {
    "ts": str,
    "id": str,
    "attempt_id": str,
    "caller": str,
    "note": str,
    "relabelled_from": str,
    "model": str,
    "requested_model": str,
    "effort": str,
    "prompt_chars": int,
    "llm_ms": int,
    "tokens_in": int,
    "tokens_out": int,
    "tokens_cache_read": int,
    "tokens_cache_create": int,
    "tokens_cache_create_1h": int,
    "usd": (int, float),
    "job": str,
    "write": bool,
    "cwd": str,
    "session": str,
    "error": str,
    "error_message": str,
    "run_dir": str,
    # tp#1697: the row came from an ``AI_AUTOMATED`` caller / reached a seat anyway.
    "automated": bool,
    "seat_violation": bool,
    # tp#2672 B3: the debate an attempt belongs to, and the close marker's own keys.
    "debate_id": str,
    "debate_round": int,
    # tp#2992 B3: a scoped (incremental) or calibration debate call. ``debate_kind`` is
    # ``incremental`` / ``calibration``; ``debate_scope`` the cost class (blind, part,
    # integration); ``debate_part`` ``K/N``; ``debate_call`` the debate-wide call
    # sequence (a retry/failover keeps it); ``debate_rev`` the debated plan revision.
    "debate_kind": str,
    "debate_scope": str,
    "debate_part": str,
    "debate_call": int,
    "debate_rev": int,
    "round_numbers": list,
    "start_seat": str,
    "final_seat": str,
}

#: A row is a debate-close marker iff its ``purpose`` is this (tp#2672 B3): never an
#: attempt, so every attempt reader skips it.
MARKER_PURPOSE = "marker"
#: The marker's ``outcome``.
OUTCOME_DEBATE_CLOSED = "debate_closed"
#: Keys a marker must not carry: it is no attempt, so no token or attempt facts.
_MARKER_FORBIDDEN = (
    "attempt_id",
    "debate_round",
    "debate_scope",
    "debate_part",
    "debate_call",
    "model",
    "requested_model",
    "effort",
    "prompt_chars",
    "llm_ms",
    "tokens_in",
    "tokens_out",
    "tokens_cache_read",
    "tokens_cache_create",
    "tokens_cache_create_1h",
    "usd",
    "write",
    "error",
    "error_message",
    "run_dir",
)

#: Keys only the runner writes (tp#2500 provenance): ``ccc record-run`` refuses them.
SOURCE_RUNNER = "runner"
RUNNER_ONLY_KEYS = ("reply_sha256", "source")

#: ``codex-in-claude provenance`` exit codes.
PROVENANCE_VERIFIED = 0
PROVENANCE_REFUSED = 1  # not found, hand-written row, digest mismatch
PROVENANCE_UNKNOWN = 3  # the ledger or the stored reply cannot be read

#: The ``outcome`` of a run an automated caller was refused before any seat (tp#1697 B14).
OUTCOME_SKIPPED = "skipped"

# sdsc's real checker began attaching a ticket note on this commit timestamp. After
# this instant, a note-less `checker` row can only be one of the two formerly
# mislabelled reply judgements; those two cannot be distinguished from each other.
REPLY_RELABEL_AFTER = datetime.fromisoformat("2026-09-21T19:11:14+02:00")
REPLY_RELABEL_PURPOSE = "reply-2nd-opinion"


def launchd_job() -> str:
    """The job label a writer files under: ``AI_JOB``, else the launchd label in
    ``XPC_SERVICE_NAME`` (``0`` and ``application.*`` are not jobs), else ``""``."""
    job = os.environ.get("AI_JOB", "").strip()
    if job:
        return job
    label = os.environ.get("XPC_SERVICE_NAME", "").strip()
    return "" if label in ("", "0") or label.startswith("application.") else label


def sanitize_note(note: str | None) -> str:
    """*note* as the ledger stores it: whitespace and control characters collapsed to
    single spaces, capped at :data:`NOTE_CHARS`. ``""`` for nothing."""
    if not note:
        return ""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in str(note)).split())
    return cleaned[:NOTE_CHARS]


def new_attempt_id() -> str:
    """A fresh ``attempt_id`` — unique per physical attempt (see the module docstring)."""
    return uuid.uuid4().hex


def is_marker(row: dict[str, Any]) -> bool:
    """True when *row* is a debate-close marker, not a physical attempt (tp#2672 B3)."""
    return row.get("purpose") == MARKER_PURPOSE


def provider_of(row: dict[str, Any]) -> str:
    """The row's provider family — ``codex`` when the key predates the field."""
    return str(row.get("provider") or "codex")


def ledger_path() -> Path:
    """``<app_home>/codex-runs.jsonl`` — published on ``ccc quota -j`` as ``codex_runs_log``."""
    return config.app_home() / LEDGER_NAME


def _iso(epoch: float) -> str:
    """Local ISO seconds with offset (``2026-09-21T10:33:39+02:00``)."""
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def attempt_records(
    result: RunResult,
    *,
    purpose: str,
    model: str,
    effort: str,
    prompt_chars: int,
    write: bool,
    workdir: str,
    note: str = "",
    caller: str = "",
    debate_id: str = "",
    debate_round: int | None = None,
    debate_tags: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The ledger lines for *result*: one per PHYSICAL attempt, oldest first.

    ``ok`` is the attempt's own verdict (a hop's refused seat is ``False`` even when the
    call as a whole succeeded on the next seat). ``error`` is the outcome label of a
    non-ok attempt; the runner's prose (``error_message``) is attached to the LAST
    attempt only, which is the one it describes. *note* (the caller's ``-N``, sanitized)
    rides on EVERY attempt of the round — a hop does not change what it was for, and so
    does *caller* (``run -X``). ``attempt_id`` is the attempt's own
    (:attr:`~command_center.codex_in_claude.RunAttempt.attempt_id`), the one ``run -j``
    reports, so a caller can reference exactly these lines. *debate_id* and
    *debate_round* (``run -D``/``-R``) ride on every attempt too (tp#2672 B3), and so
    do *debate_tags* (tp#2992 B3: ``debate_kind``/``debate_scope``/``debate_part``/
    ``debate_call``/``debate_rev`` of a scoped or calibration call; only with a
    *debate_id*, empty values left out) — a hop keeps the call sequence.
    """
    from . import automated  # pylint: disable=import-outside-toplevel
    from .codex_in_claude import _seat_pid  # pylint: disable=import-outside-toplevel

    physical = [a for a in result.attempts if not a.outcome.startswith("skipped:")]
    clean_note = sanitize_note(note)
    clean_caller = sanitize_note(caller)
    # An automated caller that reached a Codex seat (only possible under observe) is a
    # seat violation on every physical attempt it made.
    violation = automated.is_automated()
    rows: list[dict[str, Any]] = []
    for index, attempt in enumerate(physical):
        ok = attempt.outcome == "ok"
        row: dict[str, Any] = {
            "ts": _iso(attempt.ended_at),
            "provider": "codex",
            "seat": attempt.seat,
            "id": _seat_pid(attempt.seat) if attempt.seat else "",
            "attempt_id": attempt.attempt_id,
            "purpose": purpose,
            "outcome": attempt.outcome,
            "ok": ok,
            "ms": int(attempt.elapsed_s * 1000),
            "model": model,
            "effort": effort,
            "prompt_chars": prompt_chars,
            "write": write,
            "cwd": workdir,
            "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
            "source": SOURCE_RUNNER,
        }
        if getattr(attempt, "reply_sha256", ""):
            # The digest of the reply the attempt's run log stores (tp#2500 provenance).
            row["reply_sha256"] = attempt.reply_sha256
        if clean_note:
            row["note"] = clean_note
        if clean_caller:
            row["caller"] = clean_caller
        if debate_id:
            row["debate_id"] = debate_id
            if debate_round is not None:
                row["debate_round"] = int(debate_round)
            row.update(clean_debate_tags(debate_tags))
        if violation:
            row["automated"] = True
            row["seat_violation"] = True
        if getattr(attempt, "run_dir", ""):
            # The attempt's run-log directory (`codex-in-claude runlog`), when one exists.
            row["run_dir"] = attempt.run_dir
        if attempt.tokens_in or attempt.tokens_out:
            row["tokens_in"] = attempt.tokens_in
            row["tokens_out"] = attempt.tokens_out
        if not ok:
            row["error"] = attempt.outcome
            if index == len(physical) - 1 and result.error_message:
                row["error_message"] = " ".join(result.error_message.split())[:_ERROR_CHARS]
        rows.append(row)
    return rows


_DEBATE_TAG_KEYS: dict[str, type] = {
    "debate_kind": str,
    "debate_scope": str,
    "debate_part": str,
    "debate_call": int,
    "debate_rev": int,
}


def clean_debate_tags(tags: dict[str, Any] | None) -> dict[str, Any]:
    """The scoped-debate tags of one call (tp#2992 B3), typed; empty / None / wrong-typed
    values dropped, so a cost row and its ledger row carry exactly the same keys."""
    out: dict[str, Any] = {}
    for key, kind in _DEBATE_TAG_KEYS.items():
        value = (tags or {}).get(key)
        if value is None or isinstance(value, bool) or value == "":
            continue
        if kind is int and isinstance(value, int):
            out[key] = int(value)
        elif kind is str and isinstance(value, str):
            out[key] = value
    return out


def record_result(result: RunResult, **context: Any) -> int:
    """Append *result*'s physical attempts to the ledger; the number of lines written.

    Best-effort: any failure (an unwritable home, a full disk) returns 0 and the Codex
    call it describes is unaffected. Serialized with the same advisory ``flock`` the
    usage caches use, so two runners finishing together cannot interleave a line.
    """
    try:
        rows = attempt_records(result, **context)
        if not rows:
            return 0
        return _append_locked(rows)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return 0


def record_skip(  # pylint: disable=too-many-arguments
    *,
    purpose: str,
    model: str = "",
    effort: str = "",
    prompt_chars: int = 0,
    write: bool = False,
    workdir: str = "",
    note: str = "",
    caller: str = "",
) -> int:
    """Append ONE ``outcome = skipped`` row: an automated caller refused before any seat.

    No seat was chosen, so ``seat`` and ``id`` are empty (``last_runs`` ignores the line:
    it stamps no seat). Best-effort like :func:`record_result`.
    """
    row: dict[str, Any] = {
        "ts": _iso(time.time()),
        "provider": "codex",
        "seat": "",
        "id": "",
        "attempt_id": new_attempt_id(),
        "purpose": purpose,
        "outcome": OUTCOME_SKIPPED,
        "ok": False,
        "ms": 0,
        "model": model,
        "effort": effort,
        "prompt_chars": prompt_chars,
        "write": write,
        "cwd": workdir,
        "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
        "automated": True,
        "error": OUTCOME_SKIPPED,
        "source": SOURCE_RUNNER,
    }
    for key, value in (("note", note), ("caller", caller), ("job", launchd_job())):
        clean = sanitize_note(value)
        if clean:
            row[key] = clean[:JOB_CHARS] if key == "job" else clean
    try:
        return _append_locked([row])
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return 0


def _append_locked(rows: list[dict[str, Any]], path: Path | None = None) -> int:
    """Append *rows* under the ledger lock; the number written. Raises on I/O failure."""
    from . import usage  # pylint: disable=import-outside-toplevel  # cycle-safe here

    path = ledger_path() if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
    with usage._flock(path.with_suffix(".lock")):  # noqa: SLF001
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)
    return len(rows)


def validate_row(raw: Any, where: str = "row") -> dict[str, Any]:
    """*raw* (one ``ccc record-run`` object) as a ledger row, or :class:`ValueError`.

    Strict on purpose (the writer never lies about what it recorded): every
    :data:`_REQUIRED` key with its type, every known optional key with its type, an
    unknown key refused, ``provider`` one of :data:`PROVIDERS`, ``schema_version``
    :data:`SCHEMA_VERSION`. ``ts`` defaults to now, ``id`` to ``<provider>:<seat>``
    (the ccc oracle id — ``claude:work``), ``attempt_id`` to a fresh one (a writer that
    must reference the line later brings its own), ``note`` and ``caller`` are sanitized.
    """
    _check_keys(raw, where)
    provider = raw["provider"]
    if provider not in PROVIDERS:
        raise ValueError(f"{where}: provider {provider!r} not in {'/'.join(PROVIDERS)}")
    if not raw["seat"]:
        raise ValueError(f"{where}: empty seat")
    row: dict[str, Any] = {
        "ts": str(raw.get("ts") or _iso(time.time())),
        "provider": provider,
        "seat": raw["seat"],
        "id": str(raw.get("id") or f"{provider}:{raw['seat']}"),
        "attempt_id": str(raw.get("attempt_id") or new_attempt_id()),
        "purpose": raw["purpose"],
        "outcome": raw["outcome"],
        "ok": raw["ok"],
        "ms": raw["ms"],
    }
    if _epoch(row["ts"]) == 0:
        raise ValueError(f"{where}: ts {row['ts']!r} is not ISO-8601")
    for key in _OPTIONAL:
        if key in ("ts", "id", "attempt_id"):
            continue
        value = raw.get(key)
        if value is None or value == "":
            continue
        row[key] = sanitize_note(value) if key in ("note", "caller") else value
    _check_new_keys(row, where)
    if is_marker(row):
        _check_marker(raw, row, where)
    elif "round_numbers" in row or "start_seat" in row or "final_seat" in row:
        raise ValueError(f"{where}: round_numbers/start_seat/final_seat only on a marker row")
    if "error_message" in row:
        row["error_message"] = " ".join(str(row["error_message"]).split())[:_ERROR_CHARS]
    return row


def _check_new_keys(row: dict[str, Any], where: str) -> None:
    """The v1 additions (tp#1458): ``usd`` a finite number >= 0, the 1 h cache-write
    part an int >= 0, ``job`` a label capped at :data:`JOB_CHARS`."""
    usd = row.get("usd")
    if usd is not None:
        if isinstance(usd, bool) or not isinstance(usd, int | float):
            raise ValueError(f"{where}: 'usd' must be a number")
        if not 0 <= usd < float("inf"):
            raise ValueError(f"{where}: 'usd' must be >= 0")
    if row.get("tokens_cache_create_1h", 0) < 0:
        raise ValueError(f"{where}: 'tokens_cache_create_1h' must be >= 0")
    if "job" in row:
        row["job"] = sanitize_note(row["job"])[:JOB_CHARS]


def _check_marker(raw: dict[str, Any], row: dict[str, Any], where: str) -> None:
    """A ``purpose: "marker"`` row (tp#2672 B3): ``debate_id``, a non-empty list of
    int ``round_numbers`` (stored sorted and unique) and ``start_seat``; no token or
    attempt field. Its ``attempt_id`` is dropped (a marker is no attempt)."""
    forbidden = [key for key in _MARKER_FORBIDDEN if raw.get(key) not in (None, "")]
    if forbidden:
        raise ValueError(f"{where}: a marker row carries no {', '.join(forbidden)}")
    row.pop("attempt_id", None)
    if not str(row.get("debate_id") or "").strip():
        raise ValueError(f"{where}: a marker row needs 'debate_id'")
    if not str(row.get("start_seat") or "").strip():
        raise ValueError(f"{where}: a marker row needs 'start_seat'")
    rounds = row.get("round_numbers")
    if (
        not isinstance(rounds, list)
        or not rounds
        or any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in rounds)
    ):
        raise ValueError(f"{where}: a marker row needs a non-empty int list 'round_numbers'")
    row["round_numbers"] = sorted(set(rounds))


def _check_keys(raw: Any, where: str) -> None:
    """The shape half of :func:`validate_row`: an object, a known version, no unknown
    key, every required key present, every present key of its declared type."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: not a JSON object")
    version = raw.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ValueError(f"{where}: schema_version {version!r} (this ccc writes {SCHEMA_VERSION})")
    runner_only = [key for key in RUNNER_ONLY_KEYS if key in raw]
    if runner_only:
        raise ValueError(
            f"{where}: {', '.join(repr(k) for k in runner_only)} only the Codex runner "
            "writes (provenance), never `ccc record-run`"
        )
    unknown = sorted(set(raw) - {"schema_version", *_REQUIRED, *_OPTIONAL})
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}")
    missing = [key for key in _REQUIRED if key not in raw]
    if missing:
        raise ValueError(f"{where}: missing {missing[0]!r}")
    for key, kind in {**_REQUIRED, **_OPTIONAL}.items():
        if key in raw and raw[key] is not None:
            _check_type(raw[key], kind, key, where)


def _check_type(value: Any, kind: type | tuple[type, ...], key: str, where: str) -> None:
    """``bool`` is an ``int`` in Python; the ledger keeps them apart."""
    if kind is int and isinstance(value, bool) or not isinstance(value, kind):
        want = kind.__name__ if isinstance(kind, type) else "/".join(k.__name__ for k in kind)
        raise ValueError(f"{where}: {key!r} must be {want}, got {type(value).__name__}")


def append_rows(rows: list[dict[str, Any]], path: Path | None = None) -> int:
    """Append already-validated *rows*; the number written. Raises on I/O failure —
    this is the strict entrance behind ``ccc record-run``, whose exit code must say
    whether the record exists.

    A debate-close marker whose ``debate_id`` already has a marker in the ledger (or
    earlier in *rows*) is dropped, under the same lock as the append: a repeated close
    writes one marker (tp#2672 B3). The count excludes the dropped ones."""
    if not rows:
        return 0
    if not any(is_marker(row) for row in rows):
        return _append_locked(rows, path)
    from . import usage  # pylint: disable=import-outside-toplevel  # cycle-safe here

    target = ledger_path() if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    with usage._flock(target.with_suffix(".lock")):  # noqa: SLF001
        closed = {
            str(row.get("debate_id") or "")
            for row in read_runs(target, include_markers=True)
            if is_marker(row)
        }
        fresh: list[dict[str, Any]] = []
        for row in rows:
            if is_marker(row):
                debate_id = str(row.get("debate_id") or "")
                if debate_id in closed:
                    continue
                closed.add(debate_id)
            fresh.append(row)
        if fresh:
            text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in fresh)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(text)
    return len(fresh)


def read_runs(path: Path | None = None, *, include_markers: bool = False) -> list[dict[str, Any]]:
    """Every ledger line as a dict, oldest first; malformed lines are skipped.

    Debate-close markers (:func:`is_marker`) are no physical attempt and are skipped
    unless *include_markers* — every attempt reader (``last_runs``, the quota probe, the
    session handoff) keeps the default (tp#2672 B3).
    """
    path = ledger_path() if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or not row.get("ts"):
            continue
        if include_markers or not is_marker(row):
            rows.append(row)
    return rows


def verify_provenance(attempt_id: str, path: Path | None = None) -> tuple[int, dict[str, Any]]:
    """``(exit code, report)`` for ``codex-in-claude provenance -a ATTEMPT_ID`` (read-only).

    Finds the attempt's RUNNER-written row (``source = "runner"``), re-hashes the
    ``reply.txt`` its run log stores and compares the digest with the row's
    ``reply_sha256``. The report is ``{attempt_id, model, seat, purpose, session, ts,
    reply_sha256, digest_ok, reply_path, verified, why, debate_id, plan_rev}`` (``why``
    empty when verified; ``debate_id`` / ``plan_rev`` the row's ``debate_id`` and
    ``debate_rev``, null when absent — tp#2992 B3).

    Exit :data:`PROVENANCE_VERIFIED` (0) only for a runner row whose stored reply hashes
    to its digest. :data:`PROVENANCE_REFUSED` (1): no row with that id, only hand-written
    rows (no ``source = "runner"``), a runner row without ``reply_sha256``, a run log that
    names another attempt or a digest mismatch. :data:`PROVENANCE_UNKNOWN` (3): the ledger
    or the stored reply cannot be read (a pruned run log, run logs off), or the id is
    ambiguous (two runner rows). A row ``ccc record-run`` appended under the same id
    never shadows the runner row.
    """
    report: dict[str, Any] = {
        "attempt_id": attempt_id,
        "model": None,
        "seat": None,
        "purpose": None,
        "session": None,
        "ts": None,
        "reply_sha256": None,
        "digest_ok": False,
        "reply_path": None,
        "verified": False,
        "why": "",
        "debate_id": None,
        "plan_rev": None,
    }

    def _done(code: int, why: str) -> tuple[int, dict[str, Any]]:
        report["why"] = why
        report["verified"] = code == PROVENANCE_VERIFIED
        return code, report

    if not attempt_id.strip():
        return _done(PROVENANCE_REFUSED, "empty attempt id")
    rows, failure = _rows_of_attempt(attempt_id, ledger_path() if path is None else path)
    if failure is not None:
        return _done(*failure)
    if not rows:
        return _done(PROVENANCE_REFUSED, "attempt not in the run ledger")
    runner = [row for row in rows if row.get("source") == SOURCE_RUNNER]
    row = runner[0] if runner else rows[-1]
    for key in ("model", "seat", "purpose", "session", "ts"):
        value = row.get(key)
        report[key] = value if isinstance(value, str) else None
    debate_id, rev = row.get("debate_id"), row.get("debate_rev")
    report["debate_id"] = debate_id if isinstance(debate_id, str) and debate_id else None
    report["plan_rev"] = rev if isinstance(rev, int) and not isinstance(rev, bool) else None
    if not runner:
        return _done(PROVENANCE_REFUSED, "hand-written row (no source = runner)")
    if len(runner) > 1:
        return _done(PROVENANCE_UNKNOWN, f"ambiguous: {len(runner)} runner rows")
    return _done(*_check_stored_reply(row, attempt_id, report))


def _rows_of_attempt(
    attempt_id: str, path: Path
) -> tuple[list[dict[str, Any]], tuple[int, str] | None]:
    """Every ledger row naming *attempt_id*, or a ``(code, why)`` when the ledger cannot
    be read (absent: :data:`PROVENANCE_REFUSED`, unreadable: :data:`PROVENANCE_UNKNOWN`)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], (PROVENANCE_REFUSED, "no run ledger")
    except (OSError, UnicodeDecodeError) as exc:
        return [], (PROVENANCE_UNKNOWN, f"run ledger unreadable: {type(exc).__name__}")
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("attempt_id") == attempt_id:
            rows.append(row)
    return rows, None


def _check_stored_reply(
    row: dict[str, Any], attempt_id: str, report: dict[str, Any]
) -> tuple[int, str]:
    """``(code, why)`` for the runner *row*: its ``reply_sha256`` against the sha256 of the
    ``reply.txt`` its run log stores; fills *report*'s digest fields on the way."""
    digest = row.get("reply_sha256")
    if not isinstance(digest, str) or not digest:
        return PROVENANCE_REFUSED, "runner row carries no reply_sha256"
    report["reply_sha256"] = digest
    run_dir = row.get("run_dir")
    if not isinstance(run_dir, str) or not run_dir:
        return PROVENANCE_UNKNOWN, "runner row names no run log"
    reply_path = Path(run_dir) / codex_runlog.REPLY_NAME
    report["reply_path"] = str(reply_path)
    try:
        data = reply_path.read_bytes()
    except OSError as exc:
        return PROVENANCE_UNKNOWN, f"stored reply unreadable: {type(exc).__name__}"
    report["digest_ok"] = hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest)
    if not report["digest_ok"]:
        return PROVENANCE_REFUSED, "digest mismatch: the stored reply was changed"
    record = codex_runlog.read_record(Path(run_dir)) or {}
    if record.get("attempt_id") not in (None, attempt_id):
        report["digest_ok"] = False
        return PROVENANCE_REFUSED, "the run log belongs to another attempt"
    return PROVENANCE_VERIFIED, ""


def _reply_relabel_candidate(row: Any) -> bool:
    """Whether a legacy row is provably one of sdsc's reply second opinions."""
    if not isinstance(row, dict) or row.get("purpose") != "checker" or row.get("note"):
        return False
    stamp = row.get("ts")
    if not isinstance(stamp, str):
        return False
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed > REPLY_RELABEL_AFTER


def relabel_reply_history(
    path: Path | None = None, *, apply: bool = False
) -> list[tuple[int, str, str]]:
    """Find or rewrite provable legacy reply rows under the ledger lock.

    Returns ``[(line_number, timestamp, seat), ...]``. Dry-run is the default. Apply
    first copies the exact ledger to ``codex-runs.jsonl.bak``, then atomically replaces
    it; malformed/unrelated lines are preserved byte-for-byte. The operation is
    idempotent because rewritten rows no longer have purpose ``checker``.
    """
    from . import usage  # pylint: disable=import-outside-toplevel  # shared lock contract

    target = ledger_path() if path is None else path
    if not target.exists():
        return []
    with usage._flock(target.with_suffix(".lock")):  # noqa: SLF001
        raw = target.read_text(encoding="utf-8")
        lines = raw.splitlines(keepends=True)
        changed: list[tuple[int, str, str]] = []
        rewritten: list[str] = []
        for line_no, line in enumerate(lines, 1):
            ending = "\n" if line.endswith("\n") else ""
            body = line[:-1] if ending else line
            try:
                row = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                rewritten.append(line)
                continue
            if not _reply_relabel_candidate(row):
                rewritten.append(line)
                continue
            row["purpose"] = REPLY_RELABEL_PURPOSE
            row["relabelled_from"] = "checker"
            changed.append((line_no, str(row["ts"]), str(row.get("seat") or "")))
            rewritten.append(json.dumps(row, separators=(",", ":")) + ending)
        if apply and changed:
            backup = target.with_name(target.name + ".bak")
            shutil.copy2(target, backup)
            fd, temp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=target.name + ".", suffix=".tmp"
            )
            replaced = False
            try:
                os.fchmod(fd, target.stat().st_mode & 0o777)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("".join(rewritten))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, target)
                replaced = True
            finally:
                if not replaced:
                    with contextlib.suppress(OSError):
                        os.unlink(temp_name)
        return changed


def _epoch(stamp: str) -> int:
    """The epoch second of a ledger ``ts``, 0 when unparsable."""
    try:
        return int(datetime.fromisoformat(stamp).timestamp())
    except ValueError:
        return 0


def row_epoch(row: dict[str, Any]) -> int:
    """The epoch second of a ledger row's ``ts``, 0 when missing or unparsable."""
    return _epoch(str(row.get("ts") or ""))


def last_runs(rows: list[dict[str, Any]], now: int | None = None) -> dict[str, dict[str, Any]]:
    """Oracle id → the seat's newest attempt plus its 24 h count — the ``last_run`` field.

    ``{"ts", "age_s", "purpose", "outcome", "ok", "ms", "runs_24h"}``; a seat with no
    line is absent. Codex rows only: a Claude row (``provider: claude``) is the other
    family's spend and never stamps a Codex seat. ``runs_24h`` counts physical attempts,
    refusals included: a refusal is a round trip the seat was asked to bill even when it
    declined.
    """
    return summarize_seat_models(rows, now).last_runs


#: The ``outcome`` of an attempt whose seat does not serve the requested model (tp#1632).
OUTCOME_REFUSED_MODEL = "refused:model"


def normalize_model(model: object) -> str:
    """A ledger ``model`` value as a comparison key: stripped, lower-case (``""`` if none)."""
    return str(model or "").strip().lower() if isinstance(model, str) else ""


@dataclass
class SeatModelSummary:
    """What ONE pass over the ledger says per Codex seat and per (seat, model) pair.

    ``last_runs`` is exactly :func:`last_runs`'s mapping. ``models`` maps
    ``(oracle id, normalized model)`` to ``{"ok": epoch, "refused": epoch}`` — the newest
    ``ok`` attempt and the newest ``refused:model`` attempt of that model on that seat
    (0 when there is none). A row with no model, no seat id or an unparsable ``ts`` names
    no pair and is left out of ``models``.
    """

    last_runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    models: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)

    def pair(self, pid: str, model: str) -> dict[str, int]:
        """The ``{"ok", "refused"}`` epochs of (*pid*, *model*); both 0 when unseen."""
        return self.models.get((pid, normalize_model(model)), {"ok": 0, "refused": 0})


def _row_pid(row: dict[str, Any]) -> str:
    """The oracle id a Codex row names: its ``id``, else one derived from ``seat``."""
    pid = str(row.get("id") or "")
    if pid:
        return pid
    seat = str(row.get("seat") or "")
    if not seat:
        return ""
    return "codex" if seat == "default" else f"codex:{seat}"


def summarize_seat_models(rows: list[dict[str, Any]], now: int | None = None) -> SeatModelSummary:
    """Fold attempt *rows* (oldest first) into a :class:`SeatModelSummary` in ONE pass.

    Codex rows only, markers excluded (a marker is no attempt, even when a caller passes
    ``read_runs(include_markers=True)`` output). ``last_runs`` keeps :func:`last_runs`'s
    contract: the newest line per ``id`` wins and ``runs_24h`` counts refusals too.
    """
    now = int(time.time()) if now is None else now
    recent: Counter[str] = Counter()
    out = SeatModelSummary()
    for row in rows:  # oldest first, so the last write per id wins
        if provider_of(row) != "codex" or is_marker(row):
            continue  # Claude rows stamp nothing; a marker is no attempt
        epoch = _epoch(str(row.get("ts") or ""))
        raw_pid = str(row.get("id") or "")
        if now - epoch <= 86_400:
            recent[raw_pid] += 1
        if raw_pid:
            out.last_runs[raw_pid] = {
                "ts": row["ts"],
                "age_s": max(0, now - epoch),
                "purpose": str(row.get("purpose") or ""),
                "outcome": str(row.get("outcome") or ""),
                "ok": bool(row.get("ok")),
                "ms": int(row.get("ms") or 0),
            }
        pid, model = _row_pid(row), normalize_model(row.get("model"))
        if not (pid and model and epoch):
            continue
        outcome = str(row.get("outcome") or "")
        if outcome == "ok" and row.get("ok") is True:
            slot = "ok"
        elif outcome == OUTCOME_REFUSED_MODEL:
            slot = "refused"
        else:
            continue
        pair = out.models.setdefault((pid, model), {"ok": 0, "refused": 0})
        pair[slot] = max(pair[slot], epoch)
    for pid, entry in out.last_runs.items():
        entry["runs_24h"] = recent.get(pid, 0)
    return out


def seat_model_summary(path: Path | None = None, now: int | None = None) -> SeatModelSummary:
    """:func:`summarize_seat_models` over ONE :func:`read_runs` (markers excluded). Never raises.

    The single ledger read a quota snapshot makes: the ``last_run`` stamps and the
    (seat, model) refusal verdict (:func:`command_center.quota.codex_seat_eligibility`)
    both come from it. A missing or unreadable ledger is an empty summary.
    """
    try:
        return summarize_seat_models(read_runs(path), now)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return SeatModelSummary()
