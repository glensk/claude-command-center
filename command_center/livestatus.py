#!/usr/bin/env python3
"""A session's live status from Claude Code's on-disk state — stdlib only (tp#1806 B2).

``ccc statusline`` asks "what is this session doing right now?" on every render. The rules
it needs — the ``sessions/<pid>.json`` registry parse (sdk filter, pid probe), the
collapse of several entries for one id, the transcript search, the rate-limit halt check
on the transcript tail and the status precedence ladder — live here, importable without
:mod:`command_center.adapters.claude` or :mod:`command_center.models` (dataclasses and the
rest of the package). Both delegate to this module, so every caller runs the same code.

Values are plain: a registry entry is a ``dict`` of :class:`models.LiveSession` field
names, a status is the :class:`models.Status` value string. The adapter keeps its own
per-instance transcript memo around :func:`find_transcript`.

Imports: the standard library only.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=duplicate-code  # the adapter's other transcript scans share these idioms
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

#: Registry ``status`` values that mean mid-turn. Claude Code 2.1.295 writes ``busy`` |
#: ``shell`` | ``idle`` | ``waiting``; ``shell`` = a shell tool is running (the CLI's own
#: ``claude agents`` view folds it into ``busy``).
BUSY_RAW_STATUSES = frozenset({"busy", "shell"})

# Claude Code's rate-limit halt text, e.g. "You've hit your weekly limit · resets …"
# or "You've hit your session limit · resets …" (5-hour window). Matched only inside
# an isApiErrorMessage assistant record (see halt_record) so user prompts that merely
# quote the phrase never trigger it.
RATE_LIMIT_RE = re.compile(r"hit your \w[\w-]* limit", re.IGNORECASE)
# Tail size scanned for the halt: the error is always the final transcript line, so a
# small read suffices regardless of how large the full transcript is.
HALT_TAIL_BYTES = 65_536


def effective_status(raw: str | None, turn_active: bool | None) -> str:
    """The registry *raw* status with a turn-less ``shell`` read as ``idle`` (tp#1662).

    Claude Code 2.1.317 leaves the registry at ``shell`` after a turn ENDS while a
    ``run_in_background`` Bash (e.g. the keep-warm timer) still lives, so ``shell`` alone
    cannot tell a running shell tool from an idle session holding a background shell.
    The transcript can: ``turn_active is False`` (no open turn) makes it ``idle``. A
    ``True`` or unknown (``None``) *turn_active* keeps ``shell`` busy — fail closed.
    Every other status is returned unchanged.
    """
    text = raw or ""
    if text.strip().lower() == "shell" and turn_active is False:
        return "idle"
    return text


def pid_alive(pid: int) -> bool:
    """True if a process with *pid* exists (signal 0 probe)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user
    except OSError:
        return False
    return True


def pid_gone(pid: int) -> bool:
    """True only once *pid* provably no longer exists (signal 0 says no such process).

    Stricter than ``not pid_alive``: any other probe error (e.g. EPERM) counts as still
    there, so a waiter keeps waiting rather than act on a process it cannot see.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def wait_until(predicate: Callable[[], bool], timeout: float, poll: float) -> bool:
    """Poll *predicate* every *poll* s until true; ``False`` once *timeout* s passed without it."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def parse_registry_entry(
    path: Path, home_str: str, alive: Callable[[int], bool] = pid_alive
) -> dict[str, Any] | None:
    """Parse one ``sessions/<pid>.json`` into the fields of a stamped ``LiveSession``.

    ``None`` for an unreadable file, an entry without a session id, or a headless/SDK
    session. *alive* probes the pid (the adapter passes its own, patchable, probe). A
    non-numeric ``pid`` raises ``ValueError`` like it always did.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    session_id = data.get("sessionId")
    if not session_id:
        return None
    # Skip headless / SDK sessions: every `claude -p` (the daemon's own
    # summary & auto-progress calls, plus any other tool's headless runs)
    # registers here with entrypoint "sdk-cli", reusing kind "interactive".
    # They are not user sessions — left unfiltered they flood the store with
    # short-lived "parked" rows (typically at cwd "/", the launchd cwd) that
    # reconcile() then persists forever. entrypoint is the robust signal
    # (cwd-independent); kind is not (Claude reuses "interactive").
    entrypoint = str(data.get("entrypoint", "cli"))
    if entrypoint.startswith("sdk"):
        return None
    pid = int(data.get("pid", 0) or 0)
    return {
        "pid": pid,
        "session_id": session_id,
        "cwd": data.get("cwd", ""),
        "kind": data.get("kind", "interactive"),
        "entrypoint": entrypoint,
        "raw_status": data.get("status", "idle"),
        "name": data.get("name"),
        "agent": data.get("agent", "claude"),
        "started_at": int(data.get("startedAt", 0) or 0),
        "updated_at": int(data.get("updatedAt", 0) or 0),
        "status_updated_at": int(data.get("statusUpdatedAt", 0) or 0),
        "alive": alive(pid),
        "config_dir": home_str,
        "doubtful": "kind" not in data or "status" not in data,
    }


def resolve_registry_group(
    entries: Sequence[tuple[bool, int, str]],
) -> tuple[int, tuple[str, str] | None]:
    """Pick the truthful entry among ``(alive, updated_at, config_dir)`` of ONE session id.

    Returns ``(index of the chosen entry, conflict)``; *conflict* is the first two
    account dirs (sorted) when the id is LIVE under more than one account, else ``None``.

    A crashed session leaves its ``sessions/<pid>.json`` behind, so the same id can sit
    in several registries (or twice in one) with only ONE running process. Two rules:

    * **A live entry always wins.** A stale dead entry must never shadow the running
      process. Ties (and all-dead groups) break on ``updated_at`` (first one wins).
    * **A D9 conflict needs two LIVE entries in different accounts.** A dead entry never
      counts: the stale file never "exits", so flagging it would refuse resume forever.
    """
    alive = [i for i, entry in enumerate(entries) if entry[0]]
    chosen = max(alive or range(len(entries)), key=lambda i: entries[i][1])
    homes = {entries[i][2] for i in alive}
    if len(homes) > 1:
        first, second = sorted(homes)[:2]
        return chosen, (first, second)
    return chosen, None


_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")
#: Claude Code caps a ``projects/`` folder name at this many characters; a longer slug is
#: cut here and suffixed ``-<hash of the full path>``.
PROJECT_SLUG_MAX = 200


def project_slug(cwd: str) -> str:
    """Claude Code's ``projects/`` folder name for *cwd*: every non-alphanumeric char → ``-``.

    ``/Users/x/.local/a_b`` → ``-Users-x--local-a-b``. Claude Code records the
    symlink-resolved cwd (:func:`project_transcript` probes both spellings). Past
    :data:`PROJECT_SLUG_MAX` characters the real folder is the first ``PROJECT_SLUG_MAX``
    characters plus ``-<hash>``, a hash this module cannot reproduce: such a slug is
    returned whole and only :func:`project_transcript` finds its folder (by prefix).
    """
    return _NON_ALNUM_RE.sub("-", cwd)


def _project_slugs(cwd: str, resolve: Callable[[str], str]) -> list[str]:
    """The slugs of *cwd*'s own project folder: as given, then symlink-resolved."""
    slugs = [project_slug(cwd)]
    resolved = resolve(cwd)
    if resolved != cwd:
        slugs.append(project_slug(resolved))
    return slugs


def project_folders(projects_dir: Path, cwd: str) -> list[str]:
    """*cwd*'s OWN project folder(s) under *projects_dir*, whether or not they exist: where
    :func:`project_transcript` looks, for a caller probing many sessions of one *cwd*."""
    found: list[str] = []
    for slug in _project_slugs(cwd, os.path.realpath) if cwd else ():
        if len(slug) <= PROJECT_SLUG_MAX:
            found.append(str(projects_dir / slug))
            continue
        try:
            found += sorted(map(str, projects_dir.glob(f"{slug[:PROJECT_SLUG_MAX]}-*")))
        except OSError:
            continue
    return found


def project_transcript(
    projects_dir: Path,
    cwd: str,
    session_id: str,
    *,
    resolve: Callable[[str], str] = os.path.realpath,
) -> Path | None:
    """*session_id*'s transcript in *cwd*'s OWN project folder under *projects_dir*, or ``None``.

    Tries *cwd* as given, then symlink-resolved (Claude Code names the folder after the
    resolved cwd: ``/tmp/x`` lands under ``-private-tmp-x``). A slug longer than
    :data:`PROJECT_SLUG_MAX` matches ``<first PROJECT_SLUG_MAX chars>-*`` (Claude Code's
    hash suffix). Never scans other project folders. *resolve* is the symlink resolver: a
    caller resolving thousands of sessions over a few hundred folders passes a memoized
    one (``ClaudeAdapter`` does), so each distinct folder is resolved once.
    """
    if not cwd:
        return None
    name = f"{session_id}.jsonl"
    for slug in _project_slugs(cwd, resolve):
        if len(slug) <= PROJECT_SLUG_MAX:
            candidate = projects_dir / slug / name
            if candidate.is_file():
                return candidate
            continue
        try:
            hits = sorted(projects_dir.glob(f"{slug[:PROJECT_SLUG_MAX]}-*/{name}"))
        except OSError:
            hits = []
        if hits:
            return hits[0]
    return None


#: Format version of the persisted :func:`transcript_index` listing (``persist=``).
TRANSCRIPT_INDEX_VERSION = 1


def _load_index_listing(persist: Path, key: str) -> dict[str, list[Any]]:
    """The persisted ``{folder: [mtime_ns, [ids]]}`` listing of *key*; ``{}`` when absent,
    unreadable, of another version or malformed (a cold listing, never a wrong answer)."""
    try:
        doc = json.loads(persist.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("version") != TRANSCRIPT_INDEX_VERSION:
        return {}
    dirs = doc.get("dirs")
    listing = dirs.get(key) if isinstance(dirs, dict) else None
    return listing if isinstance(listing, dict) else {}


def _store_index_listing(persist: Path, key: str, listing: dict[str, list[Any]]) -> None:
    """Write *listing* as *key*'s entry of *persist* (tmp file + rename; other dirs' entries
    kept). Best effort: an unwritable file only costs the next process a cold listing."""
    try:
        doc = json.loads(persist.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict) or doc.get("version") != TRANSCRIPT_INDEX_VERSION:
        doc = {}
    dirs = doc.get("dirs")
    dirs = dirs if isinstance(dirs, dict) else {}
    dirs[key] = listing
    tmp = persist.with_name(f"{persist.name}.{os.getpid()}.tmp")
    try:
        persist.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({"version": TRANSCRIPT_INDEX_VERSION, "dirs": dirs}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, persist)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def transcript_index(projects_dir: Path, *, persist: Path | None = None) -> dict[str, str]:
    """Every ``*/<id>.jsonl`` under *projects_dir*, as ``{id: folder name}`` — one listing
    per folder.

    The batch form of :func:`find_transcript`'s ``*/<id>.jsonl`` glob: that glob stats one
    candidate per project folder for ONE id, so resolving many misplaced ids (a session
    that never had a turn, a cwd that changed) costs one full folder sweep each. Built once,
    the index answers every id. A missing or unreadable dir or folder contributes nothing;
    an id in several folders keeps the first one listed (the glob's pick is arbitrary too).
    Values are bare folder names (an index holds tens of thousands of ids, a pass reads a
    handful), so one index serves every spelling of the same dir: an account whose
    ``projects/`` is a symlink to another's.

    *persist* (a JSON file) carries each folder's listing across processes, keyed on the
    folder's ``mtime_ns``: creating, deleting or renaming an entry changes a directory's
    mtime, so a folder whose mtime matches is not listed again — one ``stat`` instead of
    one listing per folder (``ccc ls`` swept ~1,900 folders on every run for the sessions
    that never had a transcript). The mtime is read BEFORE the listing, so an entry added
    in between is listed under the old mtime and simply re-listed next time.
    """
    index: dict[str, str] = {}
    try:
        folders = [(entry.name, entry.path) for entry in os.scandir(projects_dir) if entry.is_dir()]
    except OSError:
        return index
    suffix = len(".jsonl")
    key = str(projects_dir)
    prior = _load_index_listing(persist, key) if persist is not None else {}
    listing: dict[str, list[Any]] = {}
    changed = len(prior) != len(folders)
    for folder, folder_path in folders:
        try:
            mtime_ns = os.stat(folder_path).st_mtime_ns
        except OSError:
            changed = True
            continue
        known = prior.get(folder)
        if (
            isinstance(known, list)
            and len(known) == 2
            and known[0] == mtime_ns
            and isinstance(known[1], list)
        ):
            ids: list[str] = known[1]
        else:
            changed = True
            try:
                with os.scandir(folder_path) as entries:
                    ids = [e.name[:-suffix] for e in entries if e.name.endswith(".jsonl")]
            except OSError:
                continue
        listing[folder] = [mtime_ns, ids]
        for sid in ids:
            index.setdefault(sid, folder)
    if persist is not None and changed:
        _store_index_listing(persist, key, listing)
    return index


def find_transcript(
    projects_dirs: Iterable[Path],
    cwd: str,
    session_id: str,
    *,
    glob: bool = True,
    index: Callable[[Path], dict[str, str]] | None = None,
    resolve: Callable[[str], str] = os.path.realpath,
) -> Path | None:
    """The JSONL transcript of *session_id*: first hit over *projects_dirs*, in order.

    Per dir: *cwd*'s own project folder (:func:`project_transcript`, symlinks resolved by
    *resolve*), then — when *glob* — any ``*/<id>.jsonl``: looked up in
    ``index(projects_dir)`` (a caller-held :func:`transcript_index`; a listed path that is
    gone counts as no hit) when given, else globbed. No memo: the adapter wraps its own
    around this.
    """
    for projects_dir in projects_dirs:
        candidate = project_transcript(projects_dir, cwd, session_id, resolve=resolve)
        if candidate is not None:
            return candidate
        if not glob:
            continue
        if index is not None:
            folder = index(projects_dir).get(session_id)
            if folder is not None:
                hit = projects_dir / folder / f"{session_id}.jsonl"
                if hit.exists():
                    return hit
            continue
        hits = list(projects_dir.glob(f"*/{session_id}.jsonl"))
        if hits:
            return hits[0]
    return None


def tail_records(path: Path, max_bytes: int = HALT_TAIL_BYTES) -> list[dict]:
    """Parse the JSONL records in the last *max_bytes* of *path* (most recent last).

    Reads only the tail so a multi-MB transcript stays cheap to poll each refresh.
    When the file exceeds *max_bytes* the first (possibly mid-record) line is dropped.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            truncated = size > max_bytes
            if truncated:
                handle.seek(-max_bytes, os.SEEK_END)
            chunk = handle.read()
    except OSError:
        return []
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if truncated and lines:
        lines = lines[1:]
    records: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def assistant_text(record: dict) -> str:
    """Concatenate the text blocks of an assistant transcript record (else "")."""
    message = record.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return " ".join(parts)


def halt_record(records: Iterable[dict]) -> dict | None:
    """The last main-chain assistant record of *records* when it is a rate-limit halt.

    Only the last **assistant** record counts (a trailing user record after the error —
    a queued "continue", a task notification, the auto-retry — does not lift the halt);
    sub-agent (``isSidechain``) records are ignored; ``isApiErrorMessage`` gates the
    text match so prompts that merely quote the phrase never trigger it.
    """
    last_assistant: dict | None = None
    for record in records:
        if record.get("isSidechain"):
            continue
        if record.get("type") == "assistant":
            last_assistant = record
    if last_assistant is None or not last_assistant.get("isApiErrorMessage"):
        return None
    if RATE_LIMIT_RE.search(assistant_text(last_assistant)) is None:
        return None
    return last_assistant


def derive_status_value(  # pylint: disable=too-many-return-statements,too-many-arguments  # ordered precedence ladder, one return per rule
    live: tuple[str, bool] | None,
    stored: tuple[bool, str] | None,
    halted: bool = False,
    background: bool = False,
    codex_waiting: bool = False,
    *,
    turn_active: bool | None = None,
) -> str:
    """The ``models.Status`` value for a session — the ladder behind ``derive_status``.

    *live* is ``(raw_status, alive)`` of the registry entry (``None`` = not registered),
    *stored* is ``(done, handed_off_to)`` of the stored row (``None`` = no row). See
    :func:`command_center.models.derive_status` for what each signal means.
    """
    raw = effective_status(live[0], turn_active).lower() if live is not None else ""
    is_alive = live is not None and live[1]
    busy = is_alive and raw in BUSY_RAW_STATUSES
    if stored is not None and stored[1]:
        # Terminal like done (tp#1300): the work moved to the successor. Only a turn that is
        # literally still running (the finalize message being written) reads WORKING. Once
        # the reconcile pass closed it as done (handoff done), done wins like any done row.
        done_or_handed = "done" if stored[0] else "handed_off"
        return "working" if busy else done_or_handed
    if stored is not None and stored[0]:
        if busy:
            return "working"  # done, but still mid-turn — ✓ waits for the turn to end
        return "done"
    if not is_alive:
        return "parked"
    if halted:
        return "halted"
    if raw in BUSY_RAW_STATUSES:
        return "working"
    if raw.startswith("wait"):
        return "waiting_input"
    if background:
        return "snoozed"  # idle, but a background task is still running
    if raw == "idle" and codex_waiting:
        return "waiting_codex"
    return "idle"
